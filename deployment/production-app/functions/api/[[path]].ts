/**
 * BANKRUPT AI - Cloudflare Pages Function: same-origin `/api` proxy (production).
 *
 * The browser talks only to the Pages hostname. The private backend stays on
 * 127.0.0.1:8000 and is reached through a pinned Cloudflare Tunnel origin.
 * This function strips the `/api` prefix, removes hop-by-hop and forgeable
 * forwarding headers, and preserves status, headers and every Set-Cookie.
 *
 * `fetch` sends the Host of BACKEND_ORIGIN and Workers cannot override it.
 * The backend APP_TRUSTED_HOSTS must contain that exact hostname, and
 * APP_ALLOWED_ORIGINS must contain the Pages origin. No wildcard is accepted.
 */

export interface ProductionEnv {
  /** Exact HTTPS tunnel origin, no trailing slash. Never HTTP. */
  BACKEND_ORIGIN: string;
}

export interface PagesFunctionContext {
  request: Request;
  env: ProductionEnv;
}

const HOP_BY_HOP = ['connection', 'keep-alive', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade'];

const FORWARDING = ['forwarded', 'x-forwarded-for', 'x-forwarded-host',
  'x-forwarded-proto', 'x-forwarded-port', 'x-forwarded-prefix', 'x-real-ip',
  'cf-connecting-ip', 'cf-connecting-ipv6', 'true-client-ip'];

const DNS_HOST = /^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/;

/** Only the production domain and temporary Quick Tunnel hosts are allowed. */
const ALLOWED_HOST_SUFFIXES = ['.bankruptt.xyz', '.trycloudflare.com'];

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
  if (origin.protocol !== 'https:') return null;
  if (origin.username || origin.password) return null;
  if (origin.port) return null;
  if (origin.search || origin.hash) return null;
  if (origin.pathname !== '/' && origin.pathname !== '') return null;
  if (origin.hostname.startsWith('replace-with-')) return null;
  if (!DNS_HOST.test(origin.hostname)) return null;
  if (!ALLOWED_HOST_SUFFIXES.some((suffix) => origin.hostname.endsWith(suffix))) return null;
  return origin;
}

export const onRequest = async (context: PagesFunctionContext): Promise<Response> => {
  const { request, env } = context;

  const origin = validatedOrigin(env.BACKEND_ORIGIN);
  if (!origin) {
    return errorResponse(
      500,
      'The production API origin must be an exact HTTPS bankruptt.xyz or trycloudflare.com hostname.',
    );
  }

  const incoming = new URL(request.url);
  const upstream = new URL(origin.toString());
  const rest = incoming.pathname.replace(/^\/api(?=\/|$)/, '');
  upstream.pathname = `${origin.pathname.replace(/\/+$/, '')}${rest}` || '/';
  upstream.search = incoming.search;

  const headers = new Headers(request.headers);
  for (const name of HOP_BY_HOP) headers.delete(name);
  headers.delete('host');
  for (const name of FORWARDING) headers.delete(name);
  const clientIp = request.headers.get('CF-Connecting-IP');
  if (validClientIp(clientIp)) {
    headers.set('X-Forwarded-For', clientIp);
    headers.set('X-Real-IP', clientIp);
  }
  headers.set('X-Forwarded-Proto', 'https');
  headers.set('X-Forwarded-Host', incoming.host);

  const init: RequestInit = { method: request.method, headers, redirect: 'manual' };
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    init.body = request.body;
    (init as RequestInit & { duplex?: string }).duplex = 'half';
  }

  let response: Response;
  try {
    response = await fetch(new Request(upstream.toString(), init));
  } catch {
    return errorResponse(502, 'The production backend did not respond.');
  }

  const responseHeaders = new Headers();
  const dropResponse = new Set([...HOP_BY_HOP, 'content-encoding', 'content-length']);
  response.headers.forEach((value, name) => {
    if (dropResponse.has(name.toLowerCase()) || name.toLowerCase() === 'set-cookie') return;
    responseHeaders.append(name, value);
  });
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
