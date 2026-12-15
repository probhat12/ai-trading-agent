/**
 * BANKRUPT AI - Cloudflare Pages Function: same-origin `/api` proxy (staging).
 *
 * The browser talks only to the Pages hostname, so every API request is
 * same-origin. That is required by the backend's `__Host-signal_session`
 * cookie (Secure, Path=/, HttpOnly, SameSite=Strict) and by its CSRF check.
 *
 * This function copies the request to the private backend origin, strips the
 * `/api` prefix (backend routes are unprefixed), and copies the response back.
 * The browser `Origin`, request method, query string, request body, status
 * code, headers and every `Set-Cookie` are preserved unchanged. Redirects are
 * not followed: the status and headers go back to the browser as they are.
 *
 * The `Host` header is NOT under this code's control. Workers forbid setting
 * it, so `fetch` always sends the hostname of `BACKEND_ORIGIN` - here the
 * Cloudflare Quick Tunnel hostname. Cloudflare forwards that Host to uvicorn,
 * so the backend `APP_TRUSTED_HOSTS` must list the tunnel hostname exactly
 * (never a wildcard), while `APP_ALLOWED_ORIGINS` lists the Pages origin.
 * See docs/staging-deployment.md.
 */

export interface StagingEnv {
  /** Public HTTPS origin of the tunnel, no trailing slash. Never HTTP. */
  BACKEND_ORIGIN: string;
}

export interface PagesFunctionContext {
  request: Request;
  env: StagingEnv;
}

/** Hop-by-hop headers must not be forwarded by a proxy. */
const HOP_BY_HOP = ['connection', 'keep-alive', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade'];

/**
 * Forwarding headers a browser could forge. Every one is removed before this
 * function sets its own values. The destination Cloudflare edge may add its
 * own CF-Connecting-IP; a client-supplied copy must never pass through.
 */
const FORWARDING = ['forwarded', 'x-forwarded-for', 'x-forwarded-host',
  'x-forwarded-proto', 'x-forwarded-port', 'x-forwarded-prefix', 'x-real-ip',
  'cf-connecting-ip', 'cf-connecting-ipv6', 'true-client-ip'];

/**
 * A Quick Tunnel hostname is one lower-case DNS label plus `.trycloudflare.com`.
 * Wildcards, schemes, ports, paths and extra labels are rejected. The full
 * hostname is still pinned exactly in BACKEND_ORIGIN and APP_TRUSTED_HOSTS.
 */
const TUNNEL_HOST = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.trycloudflare\.com$/;

function errorResponse(status: number, detail: string): Response {
  return new Response(JSON.stringify({ detail }), {
    status,
    headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' },
  });
}

function validClientIp(value: string | null): value is string {
  if (!value || value.length > 45) return false;
  if (!/^[0-9a-fA-F:.]+$/.test(value)) return false;
  return value.includes('.') || value.includes(':');
}

function validatedOrigin(raw: unknown): URL | null {
  if (typeof raw !== 'string' || raw.trim() !== raw) return null;
  let origin: URL;
  try {
    origin = new URL(raw);
  } catch {
    return null;
  }
  // Plain HTTP would send session cookies and CSRF tokens in clear text.
  if (origin.protocol !== 'https:') return null;
  if (origin.username || origin.password) return null;
  if (origin.port) return null;
  if (origin.search || origin.hash) return null;
  if (origin.pathname !== '/' && origin.pathname !== '') return null;
  if (origin.hostname.startsWith('replace-with-')) return null;
  if (!TUNNEL_HOST.test(origin.hostname)) return null;
  return origin;
}

export const onRequest = async (context: PagesFunctionContext): Promise<Response> => {
  const { request, env } = context;

  const origin = validatedOrigin(env.BACKEND_ORIGIN);
  if (!origin) {
    return errorResponse(
      500,
      'The staging API origin must use HTTPS and be an exact trycloudflare.com hostname.',
    );
  }

  const incoming = new URL(request.url);
  const upstream = new URL(origin.toString());
  // Drop exactly the `/api` prefix; `/apifoo` is left alone.
  const rest = incoming.pathname.replace(/^\/api(?=\/|$)/, '');
  upstream.pathname = `${origin.pathname.replace(/\/+$/, '')}${rest}` || '/';
  upstream.search = incoming.search;

  const headers = new Headers(request.headers);
  for (const name of HOP_BY_HOP) headers.delete(name);
  // fetch sends the Host of BACKEND_ORIGIN; this delete is a no-op guard.
  headers.delete('host');
  // Drop every client-supplied forwarding header before setting our own.
  // CF-Connecting-IP is set by Cloudflare at the edge and cannot be forged by
  // the browser; only a valid address token is copied.
  for (const name of FORWARDING) headers.delete(name);
  const clientIp = request.headers.get('CF-Connecting-IP');
  if (validClientIp(clientIp)) {
    headers.set('X-Forwarded-For', clientIp);
    headers.set('X-Real-IP', clientIp);
  }
  headers.set('X-Forwarded-Proto', 'https');
  // Informational only: uvicorn derives the request host from Host, not this.
  headers.set('X-Forwarded-Host', incoming.host);

  const init: RequestInit = { method: request.method, headers, redirect: 'manual' };
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    init.body = request.body;
    // Required by Node/undici for a stream body; harmless on Workers.
    (init as RequestInit & { duplex?: string }).duplex = 'half';
  }

  let response: Response;
  try {
    response = await fetch(new Request(upstream.toString(), init));
  } catch {
    return errorResponse(502, 'The staging backend did not respond.');
  }

  const responseHeaders = new Headers();
  const dropResponse = new Set([...HOP_BY_HOP, 'content-encoding', 'content-length']);
  response.headers.forEach((value, name) => {
    if (dropResponse.has(name.toLowerCase()) || name.toLowerCase() === 'set-cookie') return;
    responseHeaders.append(name, value);
  });
  // Keep every Set-Cookie header separate; a combined cookie string would be
  // rejected by the browser. getSetCookie is present on Workers and Node 20+.
  const cookieList = (response.headers as Headers & {
    getSetCookie?: () => string[];
  }).getSetCookie?.() ?? [];
  if (cookieList.length > 0) {
    for (const cookie of cookieList) responseHeaders.append('Set-Cookie', cookie);
  } else {
    const cookie = response.headers.get('set-cookie');
    if (cookie) responseHeaders.append('Set-Cookie', cookie);
  }

  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers: responseHeaders,
  });
};
