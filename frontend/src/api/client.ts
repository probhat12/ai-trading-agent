import type { Instrument, MarketStatusItem, NewsStatus, Page, SignalRecord } from './contracts';

const configuredBase = import.meta.env.VITE_API_BASE_URL?.trim() || '/api';
export const API_BASE_URL = configuredBase.replace(/\/+$/, '');
const REQUEST_TIMEOUT_MS = 8_000;

export type ApiErrorKind = 'offline' | 'timeout' | 'http' | 'invalid_response';

export class ApiError extends Error {
  constructor(message: string, readonly kind: ApiErrorKind, readonly status?: number) {
    super(message);
    this.name = 'ApiError';
  }
}

export function buildApiUrl(path: string, params?: Record<string, string | number | undefined>): string {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const url = new URL(`${API_BASE_URL}${normalizedPath}`, window.location.origin);
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value !== undefined) url.searchParams.set(key, String(value));
  }
  return url.toString();
}

async function getJson<T>(path: string, validate: (value: unknown) => T,
  params?: Record<string, string | number | undefined>): Promise<T> {
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(buildApiUrl(path, params), {
      method: 'GET',
      headers: { Accept: 'application/json' },
      signal: controller.signal,
      credentials: 'same-origin',
    });
    if (!response.ok) throw new ApiError(`The API returned HTTP ${response.status}.`, 'http', response.status);
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      throw new ApiError('The API response was not valid JSON.', 'invalid_response');
    }
    try {
      return validate(payload);
    } catch {
      throw new ApiError('The API response did not match the expected schema.', 'invalid_response');
    }
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (controller.signal.aborted) throw new ApiError('The API request timed out.', 'timeout');
    throw new ApiError('The API is unavailable. Check the connection and try again.', 'offline');
  } finally {
    window.clearTimeout(timeout);
  }
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === 'string';
const isNullableString = (value: unknown): value is string | null => value === null || isString(value);
const isNullableNumber = (value: unknown): value is number | null => value === null ||
  (typeof value === 'number' && Number.isFinite(value));
const isRecord = (value: unknown): value is Record<string, unknown> => isObject(value);

function validateInstrument(value: unknown): Instrument {
  if (!isObject(value) || !isString(value.instrument_id) || !isString(value.asset_class) ||
      !isString(value.name) || !isString(value.symbol) || !isString(value.provider) ||
      !isString(value.availability) || typeof value.market_data_available !== 'boolean' ||
      !isString(value.data_status) || !isNullableNumber(value.current_price) ||
      !isNullableString(value.freshness_at) || !isNullableString(value.last_reference_refresh)) {
    throw new Error('Invalid instrument');
  }
  return value as unknown as Instrument;
}

function validateSignal(value: unknown): SignalRecord {
  if (!isObject(value) || !isString(value.signal_id) || !isString(value.instrument_id) ||
      !isString(value.symbol) || !['LONG', 'SHORT', 'WAIT'].includes(String(value.direction)) ||
      !['active', 'target_reached', 'stopped_out', 'invalidated', 'expired'].includes(String(value.status)) ||
      !isString(value.generated_at) || !isString(value.created_at) || !isString(value.status_updated_at) ||
      !isString(value.provider) || !isRecord(value.data_sources) || !isRecord(value.data_as_of) ||
      !isRecord(value.data_age_seconds) || !Array.isArray(value.reasons)) {
    throw new Error('Invalid signal');
  }
  return value as unknown as SignalRecord;
}

function validatePage<T>(value: unknown, validateItem: (item: unknown) => T): Page<T> {
  if (!isObject(value) || !Array.isArray(value.items) || !Number.isInteger(value.limit) ||
      !Number.isInteger(value.offset) || !Number.isInteger(value.total)) throw new Error('Invalid page');
  return { items: value.items.map(validateItem), limit: value.limit as number,
    offset: value.offset as number, total: value.total as number };
}

function validateMarketStatus(value: unknown): { items: MarketStatusItem[] } {
  if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid market status');
  const items = value.items.map((item): MarketStatusItem => {
    if (!isObject(item) || !isString(item.source) || !isString(item.symbol) ||
        !isString(item.market_type) || !isString(item.timeframe) || !isString(item.availability) ||
        !isNullableString(item.as_of) || !isNullableString(item.received_at) ||
        !isNullableString(item.reason) || !isString(item.updated_at) ||
        !isNullableNumber(item.freshness_seconds) || !isNullableNumber(item.received_age_seconds)) {
      throw new Error('Invalid market status item');
    }
    return item as unknown as MarketStatusItem;
  });
  return { items };
}

function validateNewsStatus(value: unknown): NewsStatus {
  if (!isObject(value) || !isString(value.provider) || typeof value.enabled !== 'boolean' ||
      !isString(value.availability) || !isNullableString(value.last_attempt_at) ||
      !isNullableString(value.last_success_at) || !Number.isInteger(value.cached_item_count) ||
      !isNullableNumber(value.result_age_seconds) || !isNullableString(value.last_error_type) ||
      !isNullableString(value.next_request_at)) throw new Error('Invalid news status');
  return value as unknown as NewsStatus;
}

// All methods are GET-only; mutation endpoints are deliberately absent.
export const api = {
  instruments: () => getJson('/instruments', (value) => {
    if (!Array.isArray(value)) throw new Error('Invalid instrument list');
    return value.map(validateInstrument);
  }),
  cryptoTop: (limit = 8) => getJson('/instruments/crypto/top', (value) => {
    if (!Array.isArray(value)) throw new Error('Invalid crypto list');
    return value.map(validateInstrument);
  }, { limit }),
  latestSignals: (limit = 5) => getJson<Page<SignalRecord>>('/signals/latest',
    (value) => validatePage(value, validateSignal), { limit }),
  marketStatus: () => getJson('/market/status', validateMarketStatus),
  newsStatus: () => getJson('/news/status', validateNewsStatus),
};
