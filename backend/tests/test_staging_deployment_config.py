"""Static validation for the staging Cloudflare origin restriction.

These tests read the staging files only. They do not need nginx and never touch
the production files, DNS or any running host.
"""

from __future__ import annotations

import os
import pytest
import re
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STAGING = ROOT / "deployment" / "staging"
NGINX_CONF = STAGING / "nginx-staging.conf"
FETCH_SCRIPT = STAGING / "fetch-cloudflare-ips.sh"
SERVICE = STAGING / "bankrupt-ai-staging.service"
ENV_TEMPLATE = STAGING / "env.backend.staging.example"

IPV4_RANGES = [f"173.245.{n}.0/20" for n in (48, 64, 80, 96, 112)]
IPV4_RANGES += ["103.21.244.0/22", "141.101.64.0/18", "108.162.192.0/18"]
IPV6_RANGES = [
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
]

CURL_STUB = """#!/usr/bin/env bash
url=""
for arg in "$@"; do
  case "$arg" in
    http*) url="$arg" ;;
  esac
done
case "$url" in
  *ips-v4)
    if [ -n "${FAKE_V4_FILE:-}" ]; then cat "$FAKE_V4_FILE"; else exit 22; fi
    ;;
  *ips-v6)
    if [ -n "${FAKE_V6_FILE:-}" ]; then cat "$FAKE_V6_FILE"; else exit 22; fi
    ;;
  *)
    exit 2
    ;;
esac
"""

# Records every call, then either succeeds or fails. `-c <conf>` calls are the
# isolated candidate validation; a bare `nginx -t` is the live configuration.
NGINX_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$NGINX_CALL_LOG"
previous=""
for arg in "$@"; do
  if [ "$previous" = "-c" ]; then
    printf 'CONF %s\\n' "$arg" >> "$NGINX_CONF_LOG"
    if [ -f "$arg" ]; then cat "$arg" >> "$NGINX_CONF_LOG"; fi
  fi
  previous="$arg"
done
if [ "${NGINX_MODE:-pass}" = "fail-all" ]; then exit 1; fi
if [ "${NGINX_MODE:-pass}" = "fail-live" ]; then
  if [ "$1" = "-t" ] && [ "${2:-}" = "-c" ]; then exit 0; else exit 1; fi
fi
exit 0
"""


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def brace_depth_at(text: str, marker: str) -> int:
    """Return the brace nesting depth at the first line containing marker."""
    depth = 0
    for line in text.splitlines():
        if marker in line:
            return depth
        depth += line.count("{") - line.count("}")
    raise AssertionError(f"marker not found: {marker}")


# --- nginx configuration ---------------------------------------------------


def test_cloudflare_peer_is_tested_on_the_original_peer_address():
    conf = read(NGINX_CONF)
    # The peer flag comes from the generated snippet, which must use the
    # original TCP peer address, not the rewritten client address.
    assert re.search(r"if\s*\(\$cloudflare_peer\s*=\s*0\)\s*\{", conf)
    assert "return 403;" in conf
    assert "geo $remote_addr" not in conf
    assert "set $cloudflare_peer" not in conf


def test_access_module_allow_deny_is_not_used():
    # allow/deny test $remote_addr after real_ip rewrites it, which is the bug.
    for line in read(NGINX_CONF).splitlines():
        stripped = line.strip()
        assert not stripped.startswith("allow "), line
        assert not stripped.startswith("deny "), line
        assert "deny all;" not in stripped


def test_trust_list_is_included_once_in_the_http_context():
    conf = read(NGINX_CONF)
    includes = [
        line
        for line in conf.splitlines()
        if line.strip().startswith("include ")
        and "cloudflare-ips.conf" in line
    ]
    assert len(includes) == 1
    # The include holds the geo block, so it must sit in the http context.
    assert brace_depth_at(conf, "/etc/nginx/snippets/cloudflare-ips.conf") == 0
    assert brace_depth_at(conf, "limit_req_zone") == 0


def test_real_ip_accepts_only_cloudflare_and_does_not_recurse():
    conf = read(NGINX_CONF)
    assert "real_ip_header CF-Connecting-IP;" in conf
    assert "real_ip_recursive off;" in conf
    assert "real_ip_header X-Forwarded-For;" not in conf


def test_realip_trust_list_comes_only_from_the_generated_snippet():
    # No hand-written set_real_ip_from line may bypass validation.
    conf = read(NGINX_CONF)
    directives = [
        line for line in conf.splitlines() if line.strip().startswith("set_real_ip_from")
    ]
    assert directives == []
    script = read(FETCH_SCRIPT)
    assert "set_real_ip_from" in script


def test_rate_limit_uses_the_rewritten_visitor_address():
    conf = read(NGINX_CONF)
    assert "limit_req_zone $binary_remote_addr zone=bankrupt_staging_api" in conf
    assert "limit_req zone=bankrupt_staging_api" in conf
    # real_ip rewrites $remote_addr, so the zone key is the visitor address.
    assert "limit_req_zone $http_" not in conf


def test_client_supplied_forwarding_headers_are_overwritten():
    conf = read(NGINX_CONF)
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in conf
    assert "proxy_set_header X-Real-IP $remote_addr;" in conf
    assert "$proxy_add_x_forwarded_for" not in conf
    assert "$http_x_forwarded_for" not in conf
    assert "$http_cf_connecting_ip" not in conf


def test_backend_proxy_targets_loopback_only():
    conf = read(NGINX_CONF)
    assert "proxy_pass http://127.0.0.1:8001" in conf
    assert "proxy_pass http://0.0.0.0" not in conf


def test_braces_are_balanced():
    conf = read(NGINX_CONF)
    assert conf.count("{") == conf.count("}")


# --- systemd unit and environment template ---------------------------------


def test_uvicorn_trusts_forwarded_headers_only_from_loopback():
    unit = read(SERVICE)
    assert "--host 127.0.0.1" in unit
    assert "--proxy-headers" in unit
    assert "--forwarded-allow-ips=127.0.0.1" in unit
    assert "0.0.0.0" not in unit
    assert "--workers 1" in unit


def test_unit_runs_the_staging_copy_not_production():
    unit = read(SERVICE)
    assert "WorkingDirectory=/opt/bankrupt-ai-staging/backend" in unit
    assert "EnvironmentFile=/etc/bankrupt-ai/backend-staging.env" in unit
    assert "ExecStart=/opt/bankrupt-ai-staging/venv/bin/uvicorn app.main:app" in unit
    assert "--port 8001" in unit
    assert "WorkingDirectory=/opt/bankrupt-ai/backend\n" not in unit
    assert "/opt/bankrupt-ai/venv/bin/uvicorn" not in unit
    assert "EnvironmentFile=/etc/bankrupt-ai/backend.env" not in unit


def test_unit_documents_the_staging_guide():
    unit = read(SERVICE)
    # The unit names the guide inside the staging copy, which section 5 of the
    # guide requires the copy to include.
    assert "Documentation=file:/opt/bankrupt-ai-staging/docs/staging-deployment.md" in unit
    assert "Documentation=file:/opt/bankrupt-ai/docs/" not in unit
    guide = ROOT / "docs" / "staging-deployment.md"
    assert guide.is_file()
    assert "docs/staging-deployment.md" in read(guide)


def test_unit_ignores_a_copied_local_env_file():
    # app.main loads .env from the working directory or the repository root and
    # fills every key the process environment did not define. Staging must be
    # configured by its EnvironmentFile only.
    unit = read(SERVICE)
    assert "Environment=BANKRUPT_SKIP_LOCAL_ENV=1" in unit
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "BANKRUPT_SKIP_LOCAL_ENV=1" in docs


def test_unit_keeps_security_hardening():
    unit = read(SERVICE)
    for line in (
        "NoNewPrivileges=true",
        "PrivateTmp=true",
        "PrivateDevices=true",
        "ProtectSystem=strict",
        "ProtectHome=true",
        "ProtectKernelTunables=true",
        "ProtectKernelModules=true",
        "ProtectControlGroups=true",
        "RestrictSUIDSGID=true",
        "LockPersonality=true",
        "ReadWritePaths=/var/lib/bankrupt-ai-staging",
        "UMask=0077",
    ):
        assert line in unit, line
    assert "User=bankrupt-staging\n" in unit
    assert "Group=bankrupt-staging\n" in unit
    assert "User=bankrupt\n" not in unit
    assert "Group=bankrupt\n" not in unit
    assert "Restart=always" in unit


def test_unit_hides_production_paths_from_staging():
    unit = read(SERVICE)
    for path in (
        "/opt/bankrupt-ai",
        "/var/lib/bankrupt-ai",
        "/var/backups/bankrupt-ai",
        "/etc/bankrupt-ai",
    ):
        assert path in unit.split("InaccessiblePaths=")[1].split("\n")[0], path
    assert "/opt/bankrupt-ai-staging" not in unit.split("InaccessiblePaths=")[1].split("\n")[0]
    assert "/var/lib/bankrupt-ai-staging" not in unit.split("InaccessiblePaths=")[1].split("\n")[0]


def env_entries(env: str) -> list[tuple[str, str]]:
    entries = []
    for line in env.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        assert separator == "=", f"not a KEY=value line: {line!r}"
        entries.append((key, value))
    return entries


def test_env_template_keeps_secure_settings():
    env = read(ENV_TEMPLATE)
    assert "APP_ENV=staging" in env
    assert "AUTH_COOKIE_SECURE=true" in env
    assert "APP_ALLOWED_ORIGINS=https://" in env
    assert "CORS_ALLOWED_ORIGINS=\n" in env
    assert "SIGNAL_DB_PATH=/var/lib/bankrupt-ai-staging/" in env


def test_env_template_lines_are_valid_environment_lines():
    entries = env_entries(read(ENV_TEMPLATE))
    assert entries
    for key, _value in entries:
        # systemd EnvironmentFile: no `export`, no spaces, no quoting tricks.
        assert re.fullmatch(r"[A-Z][A-Z0-9_]*", key), key
    keys = [key for key, _value in entries]
    assert len(keys) == len(set(keys)), "duplicate variable names"
    # The unit's EnvironmentFile must exist as this template's target name.
    assert "backend-staging.env" in read(SERVICE)


def test_env_template_disables_background_work_until_verified():
    entries = dict(env_entries(read(ENV_TEMPLATE)))
    for key in (
        "SIGNAL_SCHEDULER_ENABLED",
        "PREDICTION_SCHEDULER_ENABLED",
        "NEWS_INTELLIGENCE_ENABLED",
        "WHALE_INTELLIGENCE_ENABLED",
        "WHALE_LIGHTER_ENABLED",
        "TELEGRAM_NOTIFICATIONS_ENABLED",
    ):
        assert entries[key] == "false", key
    assert entries["TWELVEDATA_API_KEY"] == ""
    assert entries["COINGECKO_DEMO_API_KEY"] == ""
    assert entries["TELEGRAM_BOT_TOKEN"] == ""
    assert entries["TELEGRAM_CHAT_ID"] == ""
    assert int(entries["API_RATE_LIMIT_PER_MINUTE"]) > 0


def test_env_template_keeps_every_path_on_the_staging_volume():
    entries = dict(env_entries(read(ENV_TEMPLATE)))
    for key, value in entries.items():
        if key.endswith("_PATH") or key.endswith("_DIR"):
            assert value.startswith("/var/lib/bankrupt-ai-staging/"), (key, value)
    assert "/opt/bankrupt-ai/" not in read(ENV_TEMPLATE)
    assert not any(value.startswith("data/") for value in entries.values())


def test_env_template_never_disables_authentication():
    entries = dict(env_entries(read(ENV_TEMPLATE)))
    assert "AUTH_DEV_BYPASS" not in entries
    assert entries["APP_ENV"] == "staging"
    assert entries["AUTH_COOKIE_SECURE"] == "true"
    assert entries["APP_TRUSTED_HOSTS"].strip()
    assert entries["APP_ALLOWED_ORIGINS"].strip()


def test_guide_forbids_reusing_production_credentials_and_local_env():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    # The copy step must exclude every production state file.
    assert "--exclude '.env'" in docs
    assert "--exclude '*.sqlite3'" in docs
    assert "--exclude venv" in docs
    assert "/etc/bankrupt-ai/backend-staging.env" in docs
    # No line may suggest copying the production environment file.
    assert "cp /etc/bankrupt-ai/backend.env" not in docs


def test_guide_forbids_a_public_listener_on_the_staging_port():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "no public inbound rule" in docs.lower()
    assert "127.0.0.1:8001" in docs
    assert "Nothing listens publicly on 8001" in docs


def test_guide_states_the_effective_address_is_not_the_browser():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    # The guide must not claim that the visitor address reaches the backend on
    # this two-hop path, and must name the documented Worker address.
    assert "2a06:98c0:3600::103" in docs
    assert "not** the browser address" in docs
    assert "real client address reached" not in docs
    assert "the per-address rate limit and login throttle keep working" not in docs


def test_guide_separates_the_temporary_test_from_launch():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "This is a **temporary test setup**, not a launch deployment." in docs
    assert "Permanent launch" in docs
    assert "bankruptt.xyz" in docs


def test_guide_keeps_production_paths_and_port():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "/opt/bankrupt-ai" in docs
    assert "port 8000" in docs.lower() or "8000" in docs
    assert "/opt/bankrupt-ai-staging/venv" in docs
    assert "/var/lib/bankrupt-ai-staging" in docs


def test_guide_matches_the_arogyam_host():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "Ubuntu 26.04" in docs
    assert "Arogyam" in docs
    assert "No Nginx is currently installed" in docs
    assert "127.0.0.1:8000" in docs
    assert "127.0.0.1:8001" in docs
    assert "pin-tunnel-host.sh" in docs
    assert "No nginx is required" in docs


def test_guide_creates_dedicated_user_and_directories_with_exact_commands():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "sudo groupadd --system bankrupt-staging" in docs
    assert "sudo useradd --system --gid bankrupt-staging --no-create-home" in docs
    assert "sudo install -d -o root -g root -m 755 /opt/bankrupt-ai-staging" in docs
    assert "sudo install -d -o bankrupt-staging -g bankrupt-staging -m 700 /var/lib/bankrupt-ai-staging" in docs
    assert "sudo chown -R root:bankrupt-staging /opt/bankrupt-ai-staging" in docs
    assert "sudo chmod -R g+rX,o-rwx /opt/bankrupt-ai-staging" in docs
    assert "sudo chown root:root /etc/bankrupt-ai/backend-staging.env" in docs
    assert "sudo chmod 600 /etc/bankrupt-ai/backend-staging.env" in docs
    assert "InaccessiblePaths=" in docs
    assert "bankrupt-staging:bankrupt-staging" in docs


def test_env_template_pins_an_exact_tunnel_host():
    entries = dict(env_entries(read(ENV_TEMPLATE)))
    hosts = entries["APP_TRUSTED_HOSTS"].split(",")
    for host in hosts:
        assert "*" not in host, "wildcards are forbidden"
        assert "://" not in host and "/" not in host
        assert ":" not in host and " " not in host
        assert host.endswith(".trycloudflare.com")
    origins = entries["APP_ALLOWED_ORIGINS"].split(",")
    for origin in origins:
        assert origin.startswith("https://"), origin
    assert "*" not in entries["APP_ALLOWED_ORIGINS"]


def test_pages_origin_matches_the_backend_origin_for_the_tunnel():
    entries = dict(env_entries(read(ENV_TEMPLATE)))
    backend = read(ROOT / "frontend" / "wrangler.toml")
    match = re.search(r'^BACKEND_ORIGIN = "([^"]+)"$', backend, re.MULTILINE)
    assert match, "BACKEND_ORIGIN must be a literal variable"
    backend_origin = match.group(1)
    assert backend_origin.startswith("https://")
    assert "*" not in backend_origin
    # One hostname in two places: the tunnel host is pinned, not wildcarded.
    assert backend_origin == "https://" + entries["APP_TRUSTED_HOSTS"]


# --- Pages Function --------------------------------------------------------

FUNCTION = ROOT / "frontend" / "functions" / "api" / "[[path]].ts"


def test_function_refuses_non_https_backend_origin():
    source = read(FUNCTION)
    assert "origin.protocol !== 'https:'" in source
    assert "must use HTTPS" in source
    assert "http://" not in source.split("BACKEND_ORIGIN")[-1]


def test_function_never_sets_the_host_header():
    source = read(FUNCTION)
    # A Worker cannot set Host; pretending to would hide a trusted-host bug.
    assert "headers.set('host'" not in source
    assert 'headers.set("host"' not in source
    assert "headers.delete('host')" in source
    # The documentation must not claim the proxy controls Host.
    assert "A Worker cannot set `Host`" in read(ROOT / "docs" / "staging-deployment.md")


def test_function_strips_only_the_api_prefix():
    source = read(FUNCTION)
    assert r"replace(/^\/api(?=\/|$)/, '')" in source
    assert "incoming.search" in source


def test_function_drops_forged_forwarding_headers_before_setting_them():
    source = read(FUNCTION)
    for name in (
        "'forwarded'", "'x-forwarded-for'", "'x-forwarded-host'",
        "'x-forwarded-proto'", "'x-forwarded-port'", "'x-forwarded-prefix'",
        "'x-real-ip'", "'cf-connecting-ip'", "'cf-connecting-ipv6'",
        "'true-client-ip'",
    ):
        assert name in source.split("const FORWARDING = [")[1].split("];")[0], name
    assert "for (const name of FORWARDING) headers.delete(name);" in source
    delete_at = source.index("for (const name of FORWARDING) headers.delete(name);")
    set_at = source.index("headers.set('X-Forwarded-For', clientIp);")
    assert delete_at < set_at
    assert "request.headers.get('CF-Connecting-IP')" in source
    assert "function validClientIp" in source
    assert "if (validClientIp(clientIp))" in source


def test_function_preserves_origin_body_cookies_and_redirects():
    source = read(FUNCTION)
    # Origin and Set-Cookie are never stripped or rewritten.
    deleted = [name.lower() for name in re.findall(r"headers\.delete\('([^']+)'\)", source)]
    assert "origin" not in deleted
    assert "set-cookie" not in deleted
    assert "redirect: 'manual'" in source
    assert "init.body = request.body" in source
    assert "request.method !== 'GET' && request.method !== 'HEAD'" in source
    for name in ("'connection'", "'transfer-encoding'", "'upgrade'"):
        assert name in source


def test_function_validates_an_exact_https_tunnel_host():
    source = read(FUNCTION)
    assert r"const TUNNEL_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com$/;" in source
    assert "origin.protocol !== 'https:'" in source
    assert "origin.username" in source and "origin.password" in source
    assert "origin.port" in source
    assert "origin.search" in source and "origin.hash" in source
    assert "origin.pathname !== '/'" in source
    assert "TUNNEL_HOST.test(origin.hostname)" in source
    assert "raw.trim() !== raw" in source
    assert "origin.hostname.startsWith('replace-with-')" in source
    assert "*" not in source.split("const TUNNEL_HOST = /")[1].split("/;")[0]


def test_function_copies_each_set_cookie_separately():
    source = read(FUNCTION)
    assert "getSetCookie" in source
    assert "name.toLowerCase() === 'set-cookie'" in source
    assert "responseHeaders.append('Set-Cookie', cookie)" in source
    assert "responseHeaders.delete('set-cookie')" not in source


def test_function_does_not_require_nginx_for_the_temporary_path():
    docs = read(ROOT / "docs" / "staging-deployment.md")
    assert "trycloudflare.com" in docs
    assert "127.0.0.1:8001" in docs
    assert "No nginx is required" in docs
    assert "never a wildcard" in docs.lower() or "no wildcard" in docs.lower()
    assert "*.trycloudflare.com" in docs  # named only to forbid it
    # The Function talks straight to the tunnel origin.
    source = read(FUNCTION)
    assert "nginx" not in source.lower()


# --- fetch script ----------------------------------------------------------


def run_fetch(
    tmp_path: Path,
    v4: list[str] | None,
    v6: list[str] | None,
    *,
    nginx_mode: str | None = None,
    nginx_available: bool = True,
    target_content: str | None = None,
    target_mode: int | None = None,
):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    for name, body in (("curl", CURL_STUB), ("nginx", NGINX_STUB)):
        stub = fake_bin / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    if not nginx_available:
        (fake_bin / "nginx").unlink()

    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
    env.pop("FAKE_V4_FILE", None)
    env.pop("FAKE_V6_FILE", None)
    env.pop("SKIP_NGINX_VALIDATION", None)
    env["NGINX_CALL_LOG"] = str(tmp_path / "nginx-calls.log")
    env["NGINX_CONF_LOG"] = str(tmp_path / "nginx-confs.log")
    if nginx_mode is not None:
        env["NGINX_MODE"] = nginx_mode
    if nginx_mode is None:
        # No real nginx on the test host: dry-run mode unless a stub is used.
        env["SKIP_NGINX_VALIDATION"] = "1"
    if v4 is not None:
        v4_file = tmp_path / "v4.txt"
        v4_file.write_text("\n".join(v4) + "\n", encoding="utf-8")
        env["FAKE_V4_FILE"] = str(v4_file)
    if v6 is not None:
        v6_file = tmp_path / "v6.txt"
        v6_file.write_text("\n".join(v6) + "\n", encoding="utf-8")
        env["FAKE_V6_FILE"] = str(v6_file)

    target = tmp_path / "cloudflare-ips.conf"
    if target_content is not None:
        target.write_text(target_content, encoding="utf-8")
    if target_mode is not None:
        target.chmod(target_mode)
    result = subprocess.run(
        ["bash", str(FETCH_SCRIPT), str(target)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return result, target


def test_fetch_script_generates_realip_lines_and_geo_block(tmp_path):
    result, target = run_fetch(tmp_path, IPV4_RANGES, IPV6_RANGES)
    assert result.returncode == 0, result.stderr
    snippet = read(target)
    for cidr in IPV4_RANGES + IPV6_RANGES:
        assert f"set_real_ip_from {cidr};" in snippet
        assert f"    {cidr} 1;" in snippet
    assert "geo $realip_remote_addr $cloudflare_peer {" in snippet
    assert "    default 0;" in snippet
    # The generated file must not rely on allow/deny.
    assert "allow " not in snippet
    assert "deny " not in snippet
    assert snippet.count("{") == snippet.count("}")


def test_fetch_script_refuses_failed_download_and_keeps_old_file(tmp_path):
    target = tmp_path / "cloudflare-ips.conf"
    target.write_text("old good snippet\n", encoding="utf-8")
    result, target = run_fetch(tmp_path, None, IPV6_RANGES)
    assert result.returncode != 0
    assert read(target) == "old good snippet\n"


def test_fetch_script_refuses_incomplete_ipv4_list(tmp_path):
    target = tmp_path / "cloudflare-ips.conf"
    target.write_text("old good snippet\n", encoding="utf-8")
    result, target = run_fetch(tmp_path, IPV4_RANGES[:3], IPV6_RANGES)
    assert result.returncode != 0
    assert "incomplete" in result.stderr.lower()
    assert read(target) == "old good snippet\n"


def test_fetch_script_refuses_incomplete_ipv6_list(tmp_path):
    target = tmp_path / "cloudflare-ips.conf"
    target.write_text("old good snippet\n", encoding="utf-8")
    result, target = run_fetch(tmp_path, IPV4_RANGES, IPV6_RANGES[:1])
    assert result.returncode != 0
    assert read(target) == "old good snippet\n"


def test_fetch_script_refuses_invalid_entries(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES + ["<html>error</html>"], IPV6_RANGES
    )
    assert result.returncode != 0
    assert "ipv4 validation failed" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_refuses_empty_download(tmp_path):
    result, target = run_fetch(tmp_path, [], IPV6_RANGES)
    assert result.returncode != 0
    assert not target.exists()


# --- CIDR validation (Python ipaddress) ------------------------------------


def test_fetch_script_uses_ipaddress_module():
    script = read(FETCH_SCRIPT)
    assert "ipaddress.ip_network" in script
    assert "strict=True" in script
    assert "python3" in script


def test_fetch_script_accepts_valid_ipv4_and_ipv6(tmp_path):
    result, target = run_fetch(tmp_path, IPV4_RANGES, IPV6_RANGES)
    assert result.returncode == 0, result.stderr
    snippet = read(target)
    assert "set_real_ip_from 2400:cb00::/32;" in snippet
    assert "set_real_ip_from 173.245.48.0/20;" in snippet
    assert "IPv4" in result.stdout and "IPv6" in result.stdout


def test_fetch_script_rejects_invalid_ipv4_cidr(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES[:7] + ["173.245.48.0/33"], IPV6_RANGES
    )
    assert result.returncode != 0
    assert "ipv4 validation failed" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_rejects_invalid_ipv6_cidr(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES, IPV6_RANGES[:5] + ["2400:cb00::/129"]
    )
    assert result.returncode != 0
    assert "ipv6 validation failed" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_rejects_wrong_address_family(tmp_path):
    result, target = run_fetch(tmp_path, IPV4_RANGES + ["2400:cb00::/32"], IPV6_RANGES)
    assert result.returncode != 0
    assert "wrong address family" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_rejects_ipv6_list_containing_ipv4(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES, IPV6_RANGES + ["103.21.244.0/22"]
    )
    assert result.returncode != 0
    assert "wrong address family" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_rejects_host_bits_set(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES[:7] + ["173.245.48.1/20"], IPV6_RANGES
    )
    assert result.returncode != 0
    assert not target.exists()


def test_fetch_script_rejects_duplicate_entries(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES + [IPV4_RANGES[0]], IPV6_RANGES
    )
    assert result.returncode != 0
    assert "duplicate" in result.stderr.lower()
    assert not target.exists()


def test_fetch_script_rejects_unexpected_content(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES[:7] + ["173.245.48.0/20 # cloudflare"], IPV6_RANGES
    )
    assert result.returncode != 0
    assert not target.exists()


# --- safe installation -----------------------------------------------------


def test_fetch_script_failed_nginx_validation_preserves_previous_file(tmp_path):
    result, target = run_fetch(
        tmp_path,
        IPV4_RANGES,
        IPV6_RANGES,
        nginx_mode="fail-all",
        target_content="old good snippet\n",
    )
    assert result.returncode != 0
    assert "nginx validation" in result.stderr.lower()
    assert read(target) == "old good snippet\n"
    assert not list(tmp_path.glob(".cloudflare-ips.conf.*"))


def test_fetch_script_failed_live_test_restores_previous_file(tmp_path):
    result, target = run_fetch(
        tmp_path,
        IPV4_RANGES,
        IPV6_RANGES,
        nginx_mode="fail-live",
        target_content="old good snippet\n",
    )
    assert result.returncode != 0
    assert read(target) == "old good snippet\n"
    assert not list(tmp_path.glob(".cloudflare-ips.conf.*"))


def test_fetch_script_validates_candidate_not_the_live_file(tmp_path):
    result, target = run_fetch(
        tmp_path, IPV4_RANGES, IPV6_RANGES, nginx_mode="pass"
    )
    assert result.returncode == 0, result.stderr
    confs = read(tmp_path / "nginx-confs.log")
    assert f"include {tmp_path}/.cloudflare-ips.conf.new." in confs
    # The isolated config must not include the live file being replaced.
    assert f"include {target};" not in confs
    assert "http {" in confs
    # A successful install leaves no temporary files behind.
    assert not list(tmp_path.glob(".cloudflare-ips.conf.*"))


def test_fetch_script_keeps_existing_permissions(tmp_path):
    result, target = run_fetch(
        tmp_path,
        IPV4_RANGES,
        IPV6_RANGES,
        nginx_mode="pass",
        target_content="old good snippet\n",
        target_mode=0o640,
    )
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_fetch_script_refuses_when_validation_is_required_but_nginx_missing(tmp_path):
    result, target = run_fetch(
        tmp_path,
        IPV4_RANGES,
        IPV6_RANGES,
        nginx_available=False,
        nginx_mode="pass",
        target_content="old good snippet\n",
    )
    assert result.returncode != 0
    assert "nginx" in result.stderr.lower()
    assert read(target) == "old good snippet\n"
    assert not list(tmp_path.glob(".cloudflare-ips.conf.*"))


def test_fetch_script_is_executable():
    mode = FETCH_SCRIPT.stat().st_mode
    assert mode & stat.S_IXUSR


# --- strict formatting for systemd and environment template ---------------


def test_service_unit_has_valid_systemd_formatting():
    text = read(SERVICE)
    assert text.endswith("\n")
    assert "\r" not in text and "\t" not in text
    assert text.isascii()
    sections = []
    continued = False
    for line in text.splitlines():
        if continued:
            assert line.startswith("  --"), line
            continued = line.endswith("\\")
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line.startswith("["):
            assert line in {"[Unit]", "[Service]", "[Install]"}, line
            sections.append(line)
            continue
        assert line.startswith("  ") is False, line
        assert re.match(r"^[A-Za-z][A-Za-z0-9]*=.+$", line), line
        continued = line.endswith("\\")
    assert sections == ["[Unit]", "[Service]", "[Install]"]
    assert not continued


def test_env_template_has_valid_systemd_environment_formatting():
    text = read(ENV_TEMPLATE)
    assert text.endswith("\n")
    assert "\r" not in text and "\t" not in text
    assert text.isascii()
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith("#"):
            continue
        assert re.match(r"^[A-Z][A-Z0-9_]*=[^\s]*$", line), line
    assert "export " not in text
    assert "\\\n" not in text


def test_env_template_never_uses_production_database_paths():
    text = read(ENV_TEMPLATE)
    assert "/var/lib/bankrupt-ai/" not in text
    assert "/etc/bankrupt-ai/backend.env" not in text
    assert "/opt/bankrupt-ai/venv" not in text


# --- tunnel hostname pinning helper ---------------------------------------

PIN_SCRIPT = STAGING / "pin-tunnel-host.sh"
PIN_TEST_ROOT = "BANKRUPT_PIN_TEST_ROOT"
DEFAULT_ENV_TEXT = (
    "APP_ENV=staging\n"
    "APP_TRUSTED_HOSTS=old-host.trycloudflare.com\n"
    "API_RATE_LIMIT_PER_MINUTE=300\n"
)


def pin_env(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "etc"
    directory = root / "bankrupt-ai"
    directory.mkdir(parents=True, exist_ok=True)
    return root, directory / "backend-staging.env"


def run_pin_at(
    tmp_path: Path,
    host: str,
    env_file: Path | str,
    *,
    root: Path | None = None,
    test_root: bool = True,
):
    env = os.environ.copy()
    env.pop(PIN_TEST_ROOT, None)
    if test_root:
        env[PIN_TEST_ROOT] = str(root or (tmp_path / "etc"))
    return subprocess.run(
        ["bash", str(PIN_SCRIPT), host, str(env_file)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def run_pin(
    tmp_path: Path,
    host: str,
    *,
    env_text: str = DEFAULT_ENV_TEXT,
    env_mode: int = 0o600,
):
    root, env_file = pin_env(tmp_path)
    if env_text is not None:
        env_file.write_text(env_text, encoding="utf-8")
        env_file.chmod(env_mode)
    result = run_pin_at(tmp_path, host, env_file, root=root)
    return result, env_file


def test_pin_script_is_executable_and_uses_exact_hostname():
    assert PIN_SCRIPT.stat().st_mode & stat.S_IXUSR
    source = read(PIN_SCRIPT)
    assert "APP_TRUSTED_HOSTS=" in source
    assert "trycloudflare" in source
    assert "*" in source  # named only to reject it
    assert "os.replace" in source
    assert "production_target" in source
    assert "allowed_target" in source
    assert "the production environment file is never a target" in source


def test_pin_script_updates_one_line_atomically(tmp_path):
    result, env_file = run_pin(
        tmp_path, "https://new-name.trycloudflare.com"
    )
    assert result.returncode == 0, result.stderr
    content = read(env_file)
    assert "APP_TRUSTED_HOSTS=new-name.trycloudflare.com\n" in content
    assert "APP_ENV=staging\n" in content
    assert "API_RATE_LIMIT_PER_MINUTE=300\n" in content
    assert content.count("APP_TRUSTED_HOSTS=") == 1
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert not list(env_file.parent.glob(".backend-staging.env.*"))
    assert "APP_TRUSTED_HOSTS=new-name.trycloudflare.com" in result.stdout


def test_pin_script_accepts_a_bare_exact_hostname(tmp_path):
    result, env_file = run_pin(tmp_path, "new-name.trycloudflare.com")
    assert result.returncode == 0, result.stderr
    assert "APP_TRUSTED_HOSTS=new-name.trycloudflare.com\n" in read(env_file)


def test_pin_script_rejects_wildcards_and_malformed_hosts(tmp_path):
    for bad in (
        "*.trycloudflare.com",
        "http://new-name.trycloudflare.com",
        "https://new-name.trycloudflare.com/path",
        "new-name.trycloudflare.com:443",
        "new-name.trycloudflare.com/path",
        "new-name.trycloudflare.com,other.trycloudflare.com",
        "NEW-NAME.trycloudflare.com",
        "example.com",
        "replace-with-generated-tunnel-host.trycloudflare.com",
    ):
        result, env_file = run_pin(tmp_path, bad)
        assert result.returncode != 0, bad
        assert "Refusing" in result.stderr, bad
        assert "APP_TRUSTED_HOSTS=old-host.trycloudflare.com" in read(env_file), bad
        assert not list(env_file.parent.glob(".backend-staging.env.*")), bad


def test_pin_script_requires_exactly_one_trusted_host_line(tmp_path):
    result, env_file = run_pin(
        tmp_path,
        "new-name.trycloudflare.com",
        env_text="APP_ENV=staging\n",
    )
    assert result.returncode != 0
    assert "exactly one APP_TRUSTED_HOSTS=" in result.stderr
    assert read(env_file) == "APP_ENV=staging\n"


def test_pin_script_rejects_production_env_file(tmp_path):
    root, env_file = pin_env(tmp_path)
    production = env_file.parent / "backend.env"
    production.write_text(
        "APP_TRUSTED_HOSTS=prod-host.trycloudflare.com\n", encoding="utf-8"
    )
    result = run_pin_at(
        tmp_path, "new-name.trycloudflare.com", production, root=root
    )
    assert result.returncode != 0
    assert "production" in result.stderr.lower()
    assert read(production) == "APP_TRUSTED_HOSTS=prod-host.trycloudflare.com\n"
    assert not env_file.exists()
    # The real default production path is rejected without a test override too.
    result = run_pin_at(
        tmp_path,
        "new-name.trycloudflare.com",
        "/etc/bankrupt-ai/backend.env",
        test_root=False,
    )
    assert result.returncode != 0
    assert "production" in result.stderr.lower()


def test_pin_script_rejects_paths_outside_staging_location(tmp_path):
    root, env_file = pin_env(tmp_path)
    env_file.write_text(DEFAULT_ENV_TEXT, encoding="utf-8")
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside = outside_dir / "backend-staging.env"
    outside.write_text(DEFAULT_ENV_TEXT, encoding="utf-8")
    wrong_name = env_file.parent / "other.env"
    wrong_name.write_text(DEFAULT_ENV_TEXT, encoding="utf-8")
    cases = [
        outside,
        wrong_name,
        tmp_path / "backend-staging.env",
        env_file.parent / ".." / "bankrupt-ai" / "backend-staging.env",
        "bankrupt-ai/backend-staging.env",
    ]
    for bad in cases:
        result = run_pin_at(tmp_path, "new-name.trycloudflare.com", bad, root=root)
        assert result.returncode != 0, str(bad)
        assert "Refusing" in result.stderr, str(bad)
        assert read(env_file) == DEFAULT_ENV_TEXT, str(bad)
        assert read(outside) == DEFAULT_ENV_TEXT, str(bad)
        assert read(wrong_name) == DEFAULT_ENV_TEXT, str(bad)
        assert not list(env_file.parent.glob(".backend-staging.env.*")), str(bad)


def test_pin_script_rejects_symlinked_env_file(tmp_path):
    root, env_file = pin_env(tmp_path)
    production = env_file.parent / "backend.env"
    production.write_text(
        "APP_TRUSTED_HOSTS=prod-host.trycloudflare.com\n", encoding="utf-8"
    )
    env_file.symlink_to(production)
    result = run_pin_at(tmp_path, "new-name.trycloudflare.com", env_file, root=root)
    assert result.returncode != 0
    assert "Refusing" in result.stderr
    assert read(production) == "APP_TRUSTED_HOSTS=prod-host.trycloudflare.com\n"

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside = outside_dir / "backend-staging.env"
    outside.write_text(DEFAULT_ENV_TEXT, encoding="utf-8")
    env_file.unlink()
    env_file.symlink_to(outside)
    result = run_pin_at(tmp_path, "new-name.trycloudflare.com", env_file, root=root)
    assert result.returncode != 0
    assert "Refusing" in result.stderr
    assert read(outside) == DEFAULT_ENV_TEXT
    assert not list(env_file.parent.glob(".backend-staging.env.*"))


# --- staging deployment privilege and interpreter validation ----------------

DEPLOY_SCRIPT = ROOT / "deployment" / "deploy-staging-signal-release.sh"


def test_staging_deploy_requires_root_before_interpreter_validation():
    script = read(DEPLOY_SCRIPT)
    root_check = script.index('if [[ "${EUID:-$(id -u)}" -ne 0 ]]')
    interpreter_check = script.index('[[ -x "$PYTHON_BIN" ]]')
    assert root_check < interpreter_check
    assert "/opt/bankrupt-ai-staging/venv/bin/python3" in script


def test_staging_deploy_uses_absolute_release_path_for_sudo():
    script = read(DEPLOY_SCRIPT)
    assert 'RELEASE_DIR="${RELEASE_DIR:-/home/ubuntu/bankrupt-signal-release}"' in script
    assert "$HOME/bankrupt-signal-release" not in script


@pytest.mark.skipif(os.geteuid() == 0, reason="requires a non-root caller")
def test_staging_deploy_rejects_non_root_before_preflight(tmp_path):
    result = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT)],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "must be run as root" in (result.stdout + result.stderr)
