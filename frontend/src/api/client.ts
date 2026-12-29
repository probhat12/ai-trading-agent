import type { AuditEntry, AuthSession, AuthUser, CandleIndicators, CandleResponse, ChartSignalMarker, Decision, ForexMarketSession, HorizonDirection, HorizonHistory, HorizonKey, HorizonOverview, HorizonPrediction, Instrument, LifecycleEvent, MarketCandle, MarketCollectionItem, MarketCollectionResponse, MarketDataSource, MarketDataSources, MarketMover, MarketMovers, MarketPrediction, MarketSnapshot, MarketSnapshotStatus, MarketStatusItem, MarketTimeframes, NewsEvent, NewsStatus, OperationalHealth, Page, PredictionDirection, PredictionHistory, PredictionOverview, PredictionPerformance, ProviderBudgetStatus, ProviderRequestMetrics, Quote, QuoteResponse, QuoteStatus, ScanConditionStat, ScannerAssetClass, ScannerCoverageBucket, ScannerItem, ScannerResponse, SignalDetail,
  SignalScanStatus, SignalPublication, SignalRecord, SignalScanDiagnostics, SignalStatus, SignalAnalyticsResponse, WhaleEvent, WhaleEventKind, WhaleExchange, WhaleHealth, WhalePosition, WhaleStorage, WhaleStorageStatus, WhaleTradeSummary, WhaleWallet, PerpProviderHealth, PerpFeatureRow, PerpMoversResponse, PerpCompareResponse, PerpContractDetail, PerpCandidateAssessment } from './contracts';

import type {
  AdminReferral, BillingCheckout, BillingCommission, BillingPayment, BillingPlans, BillingStatus,
  BillingWebhookResult, CommissionBalance, EmailVerificationStatus, ReferralSummary,
  RegistrationSession, VerificationDelivery, Withdrawal, WithdrawalList,
} from './contracts';

const configuredBase = import.meta.env.VITE_API_BASE_URL?.trim() || '/api';
export const API_BASE_URL = configuredBase.replace(/\/+$/, '');
const REQUEST_TIMEOUT_MS = 8_000;

export type ApiErrorKind = 'offline' | 'timeout' | 'http' | 'invalid_response' | 'aborted';

export class ApiError extends Error {
  constructor(message: string, readonly kind: ApiErrorKind, readonly status?: number,
    readonly retryAfterSeconds?: number, readonly code?: string) {
    super(message);
    this.name = 'ApiError';
  }
}

/**
 * Reads a `Retry-After` header (delta-seconds or HTTP date) so a rate-limit
 * message can tell the user when to retry instead of only that it failed.
 */
function parseRetryAfter(response: Response): number | undefined {
  const header = response.headers.get('Retry-After');
  if (!header) return undefined;
  const seconds = Number(header);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.max(1, Math.ceil(seconds));
  const date = Date.parse(header);
  if (Number.isNaN(date)) return undefined;
  return Math.max(1, Math.ceil((date - Date.now()) / 1000));
}

export function buildApiUrl(path: string, params?: Record<string, string | number | undefined>): string {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const url = new URL(`${API_BASE_URL}${normalizedPath}`, window.location.origin);
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value !== undefined && value !== '') url.searchParams.set(key, String(value));
  }
  return url.toString();
}

async function httpError(response: Response): Promise<ApiError> {
  const retryAfter = parseRetryAfter(response);
  if (response.status === 402) {
    let reason: string | undefined;
    try {
      const payload = await response.clone().json() as { entitlement?: { reason?: unknown } } | null;
      if (typeof payload?.entitlement?.reason === 'string') reason = payload.entitlement.reason;
    } catch { /* keep the default message when the body is not JSON */ }
    const message = reason === 'email_verification_required'
      ? 'Verify your email address to activate your 30-day trial. Open Billing to resend the verification link.'
      : 'Premium access required. Start your 30-day trial or subscribe in Billing.';
    return new ApiError(message, 'http', 402, retryAfter,
      reason === 'email_verification_required' ? 'email_verification_required' : 'subscription_required');
  }
  let serverMessage: string | undefined;
  let serverCode: string | undefined;
  try {
    const payload = await response.clone().json() as { detail?: unknown; code?: unknown } | null;
    const detail = payload?.detail;
    if (typeof detail === 'string' && detail.length <= 300) serverMessage = detail;
    else if (isObject(detail)) {
      if (typeof detail.message === 'string' && detail.message.length <= 300) serverMessage = detail.message;
      if (typeof detail.code === 'string') serverCode = detail.code;
    }
    if (typeof payload?.code === 'string') serverCode = payload.code;
  } catch { /* keep the default message when the body is not JSON */ }
  return new ApiError(serverMessage ?? `The API returned HTTP ${response.status}.`, 'http',
    response.status, retryAfter, serverCode);
}

async function getJson<T>(path: string, validate: (value: unknown) => T,
  params?: Record<string, string | number | undefined>, externalSignal?: AbortSignal, timeoutMs = REQUEST_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController();
  let timedOut = false;
  const abortFromCaller = () => controller.abort();
  externalSignal?.addEventListener('abort', abortFromCaller, { once: true });
  const timeout = window.setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try {
    const response = await fetch(buildApiUrl(path, params), {
      method: 'GET',
      headers: { Accept: 'application/json' },
      signal: controller.signal,
      credentials: 'include',
    });
    if (!response.ok) throw await httpError(response);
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
    if (externalSignal?.aborted) throw new ApiError('The request was superseded.', 'aborted');
    if (timedOut) throw new ApiError('The API request timed out.', 'timeout');
    throw new ApiError('The API is unavailable. Check the connection and try again.', 'offline');
  } finally {
    window.clearTimeout(timeout);
    externalSignal?.removeEventListener('abort', abortFromCaller);
  }
}

async function postJson<T>(path: string, body: unknown, validate: (value: unknown) => T,
  csrfToken?: string): Promise<T> {
  let response: Response;
  try {
    response = await fetch(buildApiUrl(path), {
      method: 'POST', credentials: 'include',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}) },
      body: JSON.stringify(body),
    });
  } catch {
    throw new ApiError('The API is unavailable. Check the connection and try again.', 'offline');
  }
  if (!response.ok) throw await httpError(response);
  let payload: unknown;
  try { payload = await response.json(); } catch { throw new ApiError('The API response was not valid JSON.', 'invalid_response'); }
  try { return validate(payload); } catch { throw new ApiError('The API response did not match the expected schema.', 'invalid_response'); }
}

async function patchJson<T>(path: string, body: unknown, validate: (value: unknown) => T, csrfToken: string): Promise<T> {
  let response: Response;
  try { response = await fetch(buildApiUrl(path), { method: 'PATCH', credentials: 'include',
    headers: { Accept: 'application/json', 'Content-Type': 'application/json', 'X-CSRF-Token': csrfToken }, body: JSON.stringify(body) }); }
  catch { throw new ApiError('The API is unavailable. Check the connection and try again.', 'offline'); }
  if (!response.ok) throw await httpError(response);
  let payload: unknown;
  try { payload = await response.json(); } catch { throw new ApiError('The API response was not valid JSON.', 'invalid_response'); }
  try { return validate(payload); } catch { throw new ApiError('The API response did not match the expected schema.', 'invalid_response'); }
}

function validateAuthSession(value: unknown): AuthSession {
  if (!isObject(value) || !(value.user === null || isObject(value.user)) ||
      !(value.csrf_token === null || isString(value.csrf_token)) ||
      !(value.expires_at === undefined || value.expires_at === null || isTimestamp(value.expires_at))) {
    throw new Error('Invalid authentication session');
  }
  if (value.user !== null) {
    const user = value.user;
    if (!isString(user.user_id) || !isString(user.username) || !['admin', 'viewer'].includes(String(user.role)) ||
        typeof user.active !== 'boolean' || !isTimestamp(user.created_at)) throw new Error('Invalid authenticated user');
  }
  return value as unknown as AuthSession;
}

function validateAuthLogin(value: unknown): AuthSession {
  const parsed = validateAuthSession(value);
  if (!parsed.user || !parsed.csrf_token) throw new Error('Invalid login response');
  return parsed;
}

function validateAuthUser(value: unknown): AuthUser {
  if (!isObject(value) || !isString(value.user_id) || !isString(value.username) ||
      !['admin', 'viewer'].includes(String(value.role)) || typeof value.active !== 'boolean' ||
      !isTimestamp(value.created_at)) throw new Error('Invalid user');
  return value as unknown as AuthUser;
}

function validateAuditEntry(value: unknown): AuditEntry {
  if (!isObject(value) || !isString(value.audit_id) || !isTimestamp(value.occurred_at) ||
      !isString(value.event) || !isNullableString(value.actor) || !isNullableString(value.target) ||
      !isNullableString(value.address) || !isNullableString(value.detail)) {
    throw new Error('Invalid audit entry');
  }
  return value as unknown as AuditEntry;
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === 'string';
const isTimestamp = (value: unknown): value is string => isString(value) && Number.isFinite(Date.parse(value));
const isNumber = (value: unknown): value is number =>
  typeof value === 'number' && Number.isFinite(value);
const isNullableString = (value: unknown): value is string | null => value === null || isString(value);
const isNullableTimestamp = (value: unknown): value is string | null => value === null || isTimestamp(value);
const isNullableNumber = (value: unknown): value is number | null => value === null ||
  (typeof value === 'number' && Number.isFinite(value));
const isNumberRecord = (value: unknown): value is Record<string, number> => isObject(value) &&
  Object.values(value).every((entry) => typeof entry === 'number' && Number.isFinite(entry));
const isStringRecord = (value: unknown): value is Record<string, string> => isObject(value) &&
  Object.values(value).every(isString);
const isUnknownRecord = (value: unknown): value is Record<string, unknown> => isObject(value);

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
  const decisions: Decision[] = ['LONG', 'SHORT', 'WAIT'];
  const statuses: SignalStatus[] = ['active', 'target_reached', 'stopped_out', 'invalidated', 'expired'];
  const nullablePrices = ['entry_low', 'entry_high', 'stop_loss', 'target1', 'target2',
    'risk_per_unit', 'reward_risk', 'target2_reward_risk'] as const;
  if (!isObject(value) || !isString(value.signal_id) || !isString(value.instrument_id) ||
      !isString(value.symbol) || !['crypto', 'forex'].includes(String(value.market_type)) || !decisions.includes(value.direction as Decision) ||
      !isString(value.strategy_name) || !isTimestamp(value.generated_at) || !isTimestamp(value.created_at) ||
      !isTimestamp(value.expires_at) || !statuses.includes(value.status as SignalStatus) ||
      !isTimestamp(value.status_updated_at) || !isString(value.provider) || !isStringRecord(value.data_sources) ||
      !isString(value.timeframe) || !isObject(value.data_as_of) || !Object.values(value.data_as_of).every(isTimestamp) || !isNumberRecord(value.data_age_seconds) ||
      !isUnknownRecord(value.indicators) || !Array.isArray(value.reasons) || !value.reasons.every(isString) ||
      !Array.isArray(value.invalidation_conditions) || !value.invalidation_conditions.every(isString) ||
      nullablePrices.some((field) => !isNullableNumber(value[field])) ||
      !(value.strategy_version === undefined || isNullableString(value.strategy_version)) ||
      !(value.strategy_commit === undefined || isNullableString(value.strategy_commit)) ||
      !(value.target3 === undefined || isNullableNumber(value.target3)) ||
      !(value.target3_reward_risk === undefined || isNullableNumber(value.target3_reward_risk)) ||
      !(value.stop_explanation === undefined || isNullableString(value.stop_explanation)) ||
      !(value.market_regime === undefined || isNullableString(value.market_regime)) ||
      !(value.risk_profile === undefined || value.risk_profile === null || isObject(value.risk_profile))) {
    throw new Error('Invalid signal');
  }
  return value as unknown as SignalRecord;
}

function validateLifecycleEvent(value: unknown): LifecycleEvent {
  if (!isObject(value) || !isString(value.event_id) || !isString(value.signal_id) ||
      !isString(value.event_type) || !isTimestamp(value.occurred_at) ||
      !isNullableString(value.candle_key) || !isUnknownRecord(value.details) ||
      !(value.detected_at === undefined || isNullableTimestamp(value.detected_at))) {
    throw new Error('Invalid lifecycle event');
  }
  return { ...(value as unknown as LifecycleEvent), detected_at: (value.detected_at as string | null | undefined) ?? null };
}

function validatePublication(value: unknown): SignalPublication | null {
  if (value === null || value === undefined) return null;
  if (!isObject(value) || !isString(value.provider) || !isString(value.entry_status)) {
    throw new Error('Invalid signal publication');
  }
  return value as unknown as SignalPublication;
}

function validateSignalDetail(value: unknown): SignalDetail {
  if (!isObject(value) || !Array.isArray(value.events)) throw new Error('Invalid signal detail');
  return { signal: validateSignal(value.signal), events: value.events.map(validateLifecycleEvent),
    publication: validatePublication(value.publication),
    excursion: isObject(value.excursion) ? value.excursion : null,
    excursion_bars: Array.isArray(value.excursion_bars) ? value.excursion_bars as Array<Record<string, unknown>> : [],
    paper_observation: isObject(value.paper_observation) ? value.paper_observation : null };
}

function validateSignalAnalytics(value: unknown): SignalAnalyticsResponse {
  if (!isObject(value) || !isObject(value.forward) || !isObject(value.historical_backtest)) {
    throw new Error('Invalid signal analytics');
  }
  const forward = value.forward;
  if (!isObject(forward.excursion) || !isObject(forward.paper) ||
      !isObject(forward.sample_quality) || !isObject(forward.observation_period) ||
      !Number.isInteger(forward.total_observed_signals) || !Number.isInteger(forward.active_unresolved) ||
      !Number.isInteger(forward.target_reached) || !Number.isInteger(forward.stopped_out) ||
      !Number.isInteger(forward.expired_or_invalidated) ||
      typeof forward.sample_quality.reliable !== 'boolean' ||
      !isNullableNumber(forward.excursion.average_mfe_r) || !isNullableNumber(forward.excursion.average_mae_r) ||
      !isNullableNumber(forward.excursion.average_time_to_mfe_hours) ||
      !isNullableNumber(forward.excursion.average_time_to_mae_hours) ||
      !isNullableNumber(forward.excursion.stopped_meaningful_favorable_pct) ||
      !isNullableNumber(forward.excursion.stopped_approached_tp1_pct) ||
      !isNullableNumber(forward.excursion.gross_expectancy_r) ||
      !isNullableNumber(forward.excursion.net_expectancy_r) ||
      !isNullableNumber(forward.paper.gross_expectancy_r) ||
      !isNullableNumber(forward.paper.net_expectancy_r) ||
      !Number.isInteger(forward.paper.total_observations) ||
      !Number.isInteger(forward.paper.unresolved) ||
      forward.paper.execution_mode !== 'paper_simulated' || forward.paper.exchange_execution !== false) {
    throw new Error('Invalid forward analytics');
  }
  const historical = value.historical_backtest;
  if (!isString(historical.label) || !isString(historical.source) ||
      !Number.isInteger(historical.closed_trades) || !Number.isInteger(historical.signals) ||
      !isNullableNumber(historical.gross_expectancy_r) || !isNullableNumber(historical.net_expectancy_r) ||
      !isNullableNumber(historical.mfe_mean_r) || !isNullableNumber(historical.mae_mean_r)) {
    throw new Error('Invalid historical analytics');
  }
  return value as unknown as SignalAnalyticsResponse;
}

function validateConditionStat(value: unknown): ScanConditionStat {
  if (!isObject(value) || !isString(value.label) ||
      !Number.isInteger(value.passed) || !Number.isInteger(value.failed) || !Number.isInteger(value.not_evaluated) ||
      (value.passed as number) < 0 || (value.failed as number) < 0 || (value.not_evaluated as number) < 0) {
    throw new Error('Invalid scan condition statistic');
  }
  return value as unknown as ScanConditionStat;
}

function validateScanDiagnostics(value: unknown): SignalScanDiagnostics {
  if (!isObject(value) || !Number.isInteger(value.stored_wait_evaluations) ||
      (value.stored_wait_evaluations as number) < 0 || !(value.scan === null || isObject(value.scan))) {
    throw new Error('Invalid signal diagnostics');
  }
  const rejectedRows = Number.isInteger(value.rejected_rows) && (value.rejected_rows as number) >= 0
    ? value.rejected_rows as number : undefined;
  const rejectionReasons = Array.isArray(value.rejection_reasons)
    ? value.rejection_reasons.filter((entry): entry is { reason: string; count: number } =>
        isObject(entry) && isString(entry.reason) && Number.isInteger(entry.count) && (entry.count as number) >= 0)
    : undefined;
  const base = { stored_wait_evaluations: value.stored_wait_evaluations as number,
    ...(rejectedRows === undefined ? {} : { rejected_rows: rejectedRows }),
    ...(rejectionReasons === undefined ? {} : { rejection_reasons: rejectionReasons }) };
  if (value.scan === null) return { scan: null, ...base };
  const scan = value.scan as Record<string, unknown>;
  const counts = ['universe_size', 'attempted', 'successfully_scanned', 'generated', 'skipped', 'failed',
    'market_closed', 'budget_denied', 'cooldown', 'assets_scanned', 'actionable', 'rejected_candidates', 'unavailable_assets'] as const;
  if (!isTimestamp(scan.started_at) || !isTimestamp(scan.completed_at) ||
      counts.some((field) => !Number.isInteger(scan[field]) || (scan[field] as number) < 0) ||
      !(scan.condition_stats === undefined || (isObject(scan.condition_stats) &&
        Object.values(scan.condition_stats).every((entry) => { validateConditionStat(entry); return true; })))) {
    throw new Error('Invalid signal scan diagnostics');
  }
  return { ...base, scan: scan as unknown as SignalScanStatus };
}

const SCANNER_CLASSES = new Set(['crypto', 'forex', 'metals']);
const SCANNER_STATUSES = new Set(['generated', 'rejected', 'skipped', 'failed', 'unavailable',
  'market_closed', 'budget_denied', 'cooldown', 'quote_unavailable', 'entry_invalidated']);

function validateMarketCollection(value: unknown): MarketCollectionResponse {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !isObject(value.coverage) ||
      !isString(value.note) || !Array.isArray(value.items) ||
      !(value.latest_cycle === null || isObject(value.latest_cycle))) {
    throw new Error('Invalid market collection');
  }
  const coverage = value.coverage;
  if (!isObject(coverage.classes) || !Number.isInteger(coverage.instruments) ||
      (coverage.instruments as number) < 0 || !isTimestamp(coverage.as_of)) {
    throw new Error('Invalid market collection coverage');
  }
  const classCoverage: Record<string, MarketCollectionResponse['coverage']['classes'][string]> = {};
  for (const [name, bucket] of Object.entries(coverage.classes)) {
    if (!isObject(bucket) ||
        ['instruments', 'collected', 'unavailable', 'stale']
          .some((field) => !Number.isInteger(bucket[field]) || (bucket[field] as number) < 0)) {
      throw new Error('Invalid market collection class coverage');
    }
    const optionalCount = (field: string) => {
      const count = bucket[field] ?? 0;
      if (!Number.isInteger(count) || (count as number) < 0) {
        throw new Error('Invalid market collection class coverage');
      }
      return count as number;
    };
    classCoverage[name] = {
      instruments: bucket.instruments as number,
      collected: bucket.collected as number,
      partial: optionalCount('partial'),
      unavailable: bucket.unavailable as number,
      stale: bucket.stale as number,
      failed: optionalCount('failed'),
    };
  }
  if (value.is_stale !== undefined && typeof value.is_stale !== 'boolean') {
    throw new Error('Invalid market collection freshness');
  }
  if (value.status !== undefined && !isString(value.status)) {
    throw new Error('Invalid market collection status');
  }
  if (value.last_error_type !== undefined && !isNullableString(value.last_error_type)) {
    throw new Error('Invalid market collection error');
  }
  if (value.data_age_seconds !== undefined && !isNullableNumber(value.data_age_seconds)) {
    throw new Error('Invalid market collection age');
  }
  const items = value.items.map((row): MarketCollectionItem => {
    if (!isObject(row) || !isString(row.symbol) || !isString(row.market_type) ||
        !isString(row.asset_class) || !isString(row.provider) || !isString(row.status) ||
        !isString(row.updated_at) || !isNullableString(row.instrument_id) ||
        !isNullableString(row.reason) || !isNullableTimestamp(row.candles_as_of) ||
        !isNullableNumber(row.price) || !isNullableNumber(row.change_24h_percent) ||
        !isNullableNumber(row.volume_24h) || !isNullableNumber(row.volatility_percent) ||
        !isNullableNumber(row.liquidity_usd) || !isNullableNumber(row.data_age_seconds) ||
        !isNullableNumber(row.freshness_seconds)) {
      throw new Error('Invalid market collection item');
    }
    return row as unknown as MarketCollectionItem;
  });
  return { checked_at: value.checked_at as string,
    status: (value.status as string | undefined) ?? 'empty',
    is_stale: (value.is_stale as boolean | undefined) ?? false,
    data_age_seconds: (value.data_age_seconds as number | null | undefined) ?? null,
    last_error_type: (value.last_error_type as string | null | undefined) ?? null,
    coverage: { ...coverage, classes: classCoverage } as MarketCollectionResponse['coverage'],
    latest_cycle: value.latest_cycle as MarketCollectionResponse['latest_cycle'],
    items, note: value.note as string };
}

function validateScanner(value: unknown): ScannerResponse {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !Array.isArray(value.items) ||
      typeof value.truncated !== 'boolean' || !isString(value.note) || !isObject(value.coverage) ||
      !(value.scan === null || isObject(value.scan)) || !(value.scan_completed_at === null || isTimestamp(value.scan_completed_at))) {
    throw new Error('Invalid scanner response');
  }
  for (const [name, bucket] of Object.entries(value.coverage)) {
    if (!SCANNER_CLASSES.has(name) || !isObject(bucket) ||
        ['instruments', 'actionable', 'rejected', 'not_published', 'unavailable']
          .some((field) => !Number.isInteger(bucket[field]) || (bucket[field] as number) < 0)) {
      throw new Error('Invalid scanner coverage');
    }
  }
  const items = value.items.map((row) => {
    if (!isObject(row) || !isString(row.symbol) || !SCANNER_CLASSES.has(row.asset_class as string) ||
        !isString(row.market_type) || !SCANNER_STATUSES.has(row.status as string) ||
        !(row.direction === null || isString(row.direction)) ||
        !(row.failed_condition === null || isString(row.failed_condition)) ||
        !(row.reason === null || isString(row.reason))) {
      throw new Error('Invalid scanner row');
    }
    return row as unknown as ScannerItem;
  });
  return { checked_at: value.checked_at as string, scan: (value.scan as SignalScanStatus | null),
    scan_completed_at: value.scan_completed_at as string | null,
    scheduler_configured: Boolean(value.scheduler_configured),
    coverage: value.coverage as Record<string, ScannerCoverageBucket>, items,
    truncated: value.truncated, note: value.note };
}

function validatePage<T>(value: unknown, validateItem: (item: unknown) => T): Page<T> {
  if (!isObject(value) || !Array.isArray(value.items) || !Number.isInteger(value.limit) ||
      !Number.isInteger(value.offset) || !Number.isInteger(value.total) ||
      (value.limit as number) < 0 || (value.offset as number) < 0 || (value.total as number) < 0) {
    throw new Error('Invalid page');
  }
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

function validateOperationalHealth(value: unknown): OperationalHealth {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !isObject(value.backend) || !isString(value.backend.status) ||
      !isObject(value.databases) || !Object.values(value.databases).every(isString) || !isObject(value.jobs) ||
      !isObject(value.jobs.signals) || !isObject(value.jobs.news) || !isObject(value.jobs.whales) ||
      !isObject(value.jobs.market_snapshots) || !isObject(value.jobs.predictions) ||
      !isObject(value.jobs.market_collection) || !isObject(value.market_data) || !isObject(value.market_data.source_status_counts)) {
    throw new Error('Invalid operational health');
  }
  const signal = value.jobs.signals;
  if (typeof signal.enabled !== 'boolean' || typeof signal.running !== 'boolean' || !isString(signal.availability) ||
      !isNullableTimestamp(signal.last_attempt_at) || !isNullableTimestamp(signal.last_success_at) ||
      !isNullableTimestamp(signal.last_completed_at) || !isNullableTimestamp(signal.last_signal_generation_at) ||
      !isNullableString(signal.last_error_type) || !Number.isInteger(signal.cycle_count) ||
      !Number.isInteger(signal.failed_instrument_count) || !Number.isInteger(signal.notification_failure_count) || !(signal.last_cycle === null || isUnknownRecord(signal.last_cycle))) {
    throw new Error('Invalid signal scheduler health');
  }
  const news = value.jobs.news;
  if (typeof news.enabled !== 'boolean' || typeof news.running !== 'boolean' || !isString(news.scheduler_status) ||
      !isString(news.availability) || !isNullableTimestamp(news.last_success_at) ||
      !isNullableNumber(news.result_age_seconds) || typeof news.is_stale !== 'boolean' || !isNullableString(news.last_error_type)) {
    throw new Error('Invalid news health');
  }
  const whales = value.jobs.whales;
  if (typeof whales.enabled !== 'boolean' || typeof whales.running !== 'boolean' || !isString(whales.availability) ||
      !isNullableString(whales.last_error_type) || !Array.isArray(whales.exchanges)) throw new Error('Invalid whale health');
  const snapshot = value.jobs.market_snapshots;
  if (!isString(snapshot.mode) || !isString(snapshot.status) || !isNullableTimestamp(snapshot.last_success_at) ||
      !isNullableTimestamp(snapshot.last_attempt_at) || !isNullableNumber(snapshot.result_age_seconds) ||
      !Number.isInteger(snapshot.cached_symbol_count) || !Number.isInteger(snapshot.symbols_with_last_error)) {
    throw new Error('Invalid snapshot health');
  }
  const predictions = value.jobs.predictions;
  if (typeof predictions.enabled !== 'boolean' || !isString(predictions.availability) ||
      !isString(predictions.mode) || !isNullableNumber(predictions.refresh_interval_seconds) ||
      !(predictions.scheduler === null || isUnknownRecord(predictions.scheduler)) ||
      !Number.isInteger(predictions.stored) || !Number.isInteger(predictions.horizon_stored) ||
      !(predictions.last_refresh === null || isUnknownRecord(predictions.last_refresh)) ||
      !(predictions.last_horizon_refresh === null || isUnknownRecord(predictions.last_horizon_refresh)) ||
      !(predictions.last_horizon_evaluation === null || isUnknownRecord(predictions.last_horizon_evaluation)) ||
      typeof predictions.calibration_available !== 'boolean' ||
      !isNullableString(predictions.calibration_generated_at)) {
    throw new Error('Invalid prediction automation health');
  }
  const collection = value.jobs.market_collection;
  if (!isString(collection.mode) || !isString(collection.status) ||
      !isNullableTimestamp(collection.last_success_at) || !isNullableTimestamp(collection.last_attempt_at) ||
      !isNullableNumber(collection.result_age_seconds) || !Number.isInteger(collection.collected_count) ||
      !Number.isInteger(collection.partial_count) || !Number.isInteger(collection.stale_count) ||
      !Number.isInteger(collection.failed_count) || !Number.isInteger(collection.unavailable_count) ||
      !Number.isInteger(collection.universe_discovered) || !Number.isInteger(collection.universe_supported) ||
      typeof collection.stale_after_seconds !== 'number' || typeof collection.is_stale !== 'boolean' ||
      !isNullableString(collection.last_error_type) || typeof collection.enabled !== 'boolean' ||
      typeof collection.running !== 'boolean' || !isString(collection.availability)) {
    throw new Error('Invalid market collection health');
  }
  const exchanges = whales.exchanges.map((entry) => validateWhaleHealth({ enabled: whales.enabled,
    availability: whales.availability, last_error_type: whales.last_error_type, items: [entry] }).items[0]!);
  return { ...value, jobs: { ...value.jobs, whales: { ...whales, exchanges } } } as unknown as OperationalHealth;
}

function validateNewsEvent(value: unknown): NewsEvent {
  if (!isObject(value) || !isString(value.news_id) || !isString(value.provider) || !isString(value.attribution) ||
      !isString(value.title) || !isString(value.original_url) || !isString(value.publisher_domain) ||
      !isNullableTimestamp(value.source_published_at) || !isString(value.timestamp_provenance) ||
      !isTimestamp(value.gdelt_seen_at) || !isTimestamp(value.collected_at) ||
      !isNullableString(value.source_language) || !isNullableString(value.source_country) ||
      !isString(value.category) || !isString(value.importance) || !isString(value.market_risk) ||
      !isString(value.rationale) || !isNullableNumber(value.rule_confidence) ||
      !['fresh', 'stale'].includes(String(value.freshness_status)) || !isString(value.evidence_status) ||
      !isNullableString(value.event_group_id) || !Array.isArray(value.assets)) throw new Error('Invalid news event');
  const assets = value.assets.map((entry) => {
    if (!isObject(entry) || !isString(entry.instrument_id) || !isString(entry.symbol) || !isString(entry.matched_phrase) ||
        !isString(entry.evidence) || !isNullableNumber(entry.rule_confidence)) throw new Error('Invalid news asset match');
    return entry;
  });
  return { ...value, assets } as unknown as NewsEvent;
}

function validateNewsStatus(value: unknown): NewsStatus {
  if (!isObject(value) || !isString(value.provider) || typeof value.enabled !== 'boolean' ||
      !isString(value.availability) || !isNullableString(value.last_attempt_at) ||
      !isNullableString(value.last_success_at) || !Number.isInteger(value.cached_item_count) ||
      !isNullableNumber(value.result_age_seconds) || !isNullableString(value.last_error_type) ||
      !isNullableString(value.next_request_at) || typeof value.is_stale !== 'boolean' ||
      !Number.isInteger(value.stale_after_seconds) || (value.stale_after_seconds as number) < 0) throw new Error('Invalid news status');
  return value as unknown as NewsStatus;
}

function validateMarketMover(value: unknown): MarketMover {
  if (!isObject(value) || !isString(value.symbol) || !isString(value.wire_symbol) ||
      !isString(value.name) || !isNullableNumber(value.rank) || !isNullableNumber(value.price) ||
      !isNullableNumber(value.change_24h_percent) || !isNullableNumber(value.market_cap) ||
      !['crypto', 'metals'].includes(String(value.asset_class)) || !isNullableString(value.image_url)) {
    throw new Error('Invalid market mover');
  }
  return value as unknown as MarketMover;
}

function validateMarketMovers(value: unknown): MarketMovers {
  if (!isObject(value) || !isNullableTimestamp(value.as_of) || !Number.isInteger(value.universe_size) ||
      !Number.isInteger(value.supported_count) || typeof value.stale !== 'boolean' ||
      !isNullableString(value.error) || !isString(value.note) ||
      !Array.isArray(value.gainers) || !Array.isArray(value.losers)) {
    throw new Error('Invalid market movers');
  }
  return { ...value, gainers: value.gainers.map(validateMarketMover),
    losers: value.losers.map(validateMarketMover) } as unknown as MarketMovers;
}

function validateMarketSnapshots(value: unknown): MarketSnapshot[] {
  const statuses: MarketSnapshotStatus[] = ['fresh', 'stale', 'unavailable', 'unsupported', 'ambiguous'];
  if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid market snapshots');
  return value.items.map((item): MarketSnapshot => {
    const numericFields = ['last_price', 'price_change_24h', 'price_change_percent_24h', 'high_24h', 'low_24h', 'base_volume_24h', 'quote_volume_24h', 'freshness_seconds'] as const;
    if (!isObject(item) || !isString(item.instrument_id) || !isNullableString(item.exchange_symbol) ||
        !statuses.includes(item.status as MarketSnapshotStatus) || !isNullableTimestamp(item.provider_timestamp) ||
        !isNullableTimestamp(item.fetched_at) || !isNullableString(item.reason) ||
        numericFields.some((field) => !isNullableNumber(item[field])) ||
        (item.last_price !== null && (item.last_price as number) <= 0) ||
        (item.freshness_seconds !== null && (item.freshness_seconds as number) < 0) ||
        (['fresh', 'stale'].includes(String(item.status)) && (item.last_price === null || !item.exchange_symbol || !item.fetched_at || !item.provider_timestamp)) ||
        (!['fresh', 'stale'].includes(String(item.status)) && item.last_price !== null)) throw new Error('Invalid market snapshot');
    return item as unknown as MarketSnapshot;
  });
}

function validateWhaleEvent(value: unknown): WhaleEvent {
  if (!isObject(value) || !isString(value.event_id) || !['hyperliquid', 'lighter'].includes(String(value.exchange)) ||
      !['trade', 'position_increase', 'position_reduction', 'liquidation'].includes(String(value.event_kind)) ||
      !isNullableString(value.wallet) || !isString(value.instrument) || !isNullableTimestamp(value.occurred_at) ||
      !isTimestamp(value.observed_at) || !isString(value.source) || !isString(value.quality) ||
      typeof value.alert !== 'boolean' || !Number.isInteger(value.repeat_count) || !isObject(value.details)) throw new Error('Invalid whale event');
  return value as unknown as WhaleEvent;
}
function validateWhalePosition(value: unknown): WhalePosition {
  if (!isObject(value) || !['hyperliquid', 'lighter'].includes(String(value.exchange)) || !isString(value.wallet) ||
      !isString(value.instrument) || !['long', 'short'].includes(String(value.direction)) || !isNumberRecord({size: value.size}) ||
      !isTimestamp(value.observed_at) || !isString(value.source) || value.verified !== true) throw new Error('Invalid whale position');
  return value as unknown as WhalePosition;
}
function validateWhaleWallet(value: unknown): WhaleWallet {
  if (!isObject(value) || !isString(value.wallet_id) || !['hyperliquid', 'lighter'].includes(String(value.exchange)) ||
      !isString(value.address) || !isNullableString(value.label) || typeof value.active !== 'boolean' ||
      !isTimestamp(value.first_seen_at) || !isTimestamp(value.last_seen_at)) throw new Error('Invalid tracked wallet');
  return value as unknown as WhaleWallet;
}
function validateWhaleHealth(value: unknown): { enabled: boolean; availability: string; last_error_type: string | null; items: WhaleHealth[]; min_trade_usd?: number; auto_prune?: boolean; storage?: WhaleStorageStatus } {
  if (!isObject(value) || typeof value.enabled !== 'boolean' || !isString(value.availability) ||
      !isNullableString(value.last_error_type) || !Array.isArray(value.items)) throw new Error('Invalid whale health');
  const items = value.items.map((entry): WhaleHealth => {
    if (!isObject(entry) || !['hyperliquid', 'lighter'].includes(String(entry.exchange)) ||
        typeof entry.enabled !== 'boolean' || !isString(entry.availability) || !isNullableTimestamp(entry.last_attempt_at) ||
        !isNullableTimestamp(entry.last_success_at) || !isNullableTimestamp(entry.last_event_at) ||
        !Number.isInteger(entry.event_count) || !Number.isInteger(entry.tracked_wallet_count) ||
        !isNullableString(entry.last_error_type) || !isString(entry.coverage_note) ||
        typeof entry.is_stale !== 'boolean' || !Number.isInteger(entry.stale_after_seconds) ||
        !(entry.public_trade_stream_status === undefined || isString(entry.public_trade_stream_status)) ||
        !(entry.public_trade_stream_last_connected_at === undefined || isNullableTimestamp(entry.public_trade_stream_last_connected_at)) ||
        !(entry.public_trade_stream_error_type === undefined || isNullableString(entry.public_trade_stream_error_type))) throw new Error('Invalid whale health item');
    return entry as unknown as WhaleHealth;
  });
  return {...value, items} as unknown as { enabled: boolean; availability: string; last_error_type: string | null; items: WhaleHealth[]; min_trade_usd?: number; auto_prune?: boolean; storage?: WhaleStorageStatus };
}

const nullableNumberArray = (value: unknown): (number | null)[] => {
  if (!Array.isArray(value) || !value.every(isNullableNumber)) throw new Error('Invalid numeric series');
  return value as (number | null)[];
};

function validateMarketCandle(value: unknown): MarketCandle {
  if (!isObject(value) || !Number.isInteger(value.time) || (value.time as number) < 0 ||
      !isTimestamp(value.open_time) || !isTimestamp(value.close_time) ||
      !isNullableNumber(value.volume) || typeof value.is_closed !== 'boolean' ||
      ['open', 'high', 'low', 'close'].some((field) => !isNullableNumber(value[field]) || value[field] === null)) {
    throw new Error('Invalid market candle');
  }
  return value as unknown as MarketCandle;
}

function validateForexSession(value: unknown): ForexMarketSession {
  if (!isObject(value) || typeof value.open !== 'boolean' || !isString(value.session) ||
      !isNullableTimestamp(value.next_open_at) || !isString(value.timezone) || !isString(value.note)) {
    throw new Error('Invalid forex market session');
  }
  return value as unknown as ForexMarketSession;
}

function validateIndicators(value: unknown): CandleIndicators {
  if (!isObject(value) || !isObject(value.macd) || !isString(value.note) ||
      !Number.isInteger(value.candle_count) || (value.candle_count as number) < 0) {
    throw new Error('Invalid candle indicators');
  }
  const macd = value.macd;
  const arrays = [value.ema20, value.ema50, value.ema200, value.rsi14, macd.line, macd.signal, macd.histogram]
    .map(nullableNumberArray);
  // Series must line up with the candle batch; a mismatch would misalign overlays.
  if (arrays.some((series) => series.length !== value.candle_count)) throw new Error('Misaligned candle indicators');
  return value as unknown as CandleIndicators;
}

function validateChartSignal(value: unknown): ChartSignalMarker {
  if (!isObject(value) || !isString(value.signal_id) || !['LONG', 'SHORT'].includes(String(value.direction)) ||
      !isString(value.status) || !Number.isInteger(value.time) || !isTimestamp(value.generated_at) ||
      !isNullableNumber(value.entry_low) || !isNullableNumber(value.entry_high) ||
      !isNullableNumber(value.stop_loss) || !isNullableNumber(value.target1) ||
      !isNullableNumber(value.target2) || !isNullableString(value.reason)) {
    throw new Error('Invalid chart signal marker');
  }
  return value as unknown as ChartSignalMarker;
}

function validateCandles(value: unknown): CandleResponse {
  if (!isObject(value) || !isString(value.instrument_id) || !isString(value.symbol) ||
      !['crypto', 'forex'].includes(String(value.market_type)) || !isString(value.provider) ||
      !isString(value.timeframe) || !Number.isInteger(value.timeframe_seconds) ||
      !isObject(value.requested) || !Number.isInteger(value.requested.limit) ||
      !isNullableTimestamp(value.start) || !isNullableTimestamp(value.end) ||
      !Number.isInteger(value.returned) || !Number.isInteger(value.limit) ||
      typeof value.has_more !== 'boolean' || !isNullableTimestamp(value.next_end) ||
      !Array.isArray(value.candles) || !Array.isArray(value.missing_intervals) ||
      !value.missing_intervals.every(isTimestamp) || !Number.isInteger(value.missing_count) ||
      typeof value.complete !== 'boolean' || !isString(value.gap_detection) ||
      typeof value.cached !== 'boolean' || !isTimestamp(value.fetched_at) ||
      !isNullableNumber(value.data_age_seconds) || !Array.isArray(value.signals) ||
      !(value.indicators === null || value.indicators === undefined || isObject(value.indicators)) ||
      !(value.market_session === undefined || isObject(value.market_session))) {
    throw new Error('Invalid candle response');
  }
  const candles = value.candles.map(validateMarketCandle);
  if (value.returned !== candles.length) throw new Error('Candle count mismatch');
  return {
    ...value,
    candles,
    signals: value.signals.map(validateChartSignal),
    indicators: value.indicators ? validateIndicators(value.indicators) : null,
    market_session: value.market_session ? validateForexSession(value.market_session) : undefined,
  } as unknown as CandleResponse;
}

function validateQuote(value: unknown): Quote {
  const statuses: QuoteStatus[] = ['live', 'stale', 'unavailable'];
  if (!isObject(value) || !isString(value.symbol) || !['crypto', 'forex'].includes(String(value.market)) ||
      !statuses.includes(value.status as QuoteStatus) || !isString(value.source) ||
      !isNullableNumber(value.price) || !isNullableNumber(value.bid) || !isNullableNumber(value.ask) ||
      !isNullableNumber(value.change_pct) || !isNullableTimestamp(value.timestamp) ||
      !isNullableTimestamp(value.received_at) || typeof value.is_stale !== 'boolean' ||
      !isNullableString(value.reason)) {
    throw new Error('Invalid quote');
  }
  if ((value.price !== null && (value.price as number) <= 0) ||
      (value.bid !== null && (value.bid as number) <= 0) ||
      (value.ask !== null && (value.ask as number) <= 0) ||
      (value.bid !== null && value.ask !== null && (value.ask as number) < (value.bid as number))) {
    throw new Error('Invalid quote price');
  }
  // Stale and unavailable items must never validate as live.
  if (value.status === 'live' && (value.is_stale || value.price === null)) throw new Error('Invalid live quote');
  if (value.status === 'stale' && (!value.is_stale || value.price === null)) throw new Error('Invalid stale quote');
  if (value.status === 'unavailable' && !value.is_stale) throw new Error('Invalid unavailable quote');
  return value as unknown as Quote;
}

function validateQuotes(value: unknown): QuoteResponse {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !Array.isArray(value.items)) {
    throw new Error('Invalid quotes response');
  }
  return { checked_at: value.checked_at, items: value.items.map(validateQuote) };
}

function validateTimeframes(value: unknown): MarketTimeframes {
  if (!isObject(value) || !isString(value.default) || !Array.isArray(value.timeframes) ||
      !isObject(value.markets) || !Array.isArray(value.markets.crypto) || !Array.isArray(value.markets.forex) ||
      !isObject(value.limits) || !Number.isInteger(value.limits.default) ||
      !Number.isInteger(value.limits.max) || !isString(value.note)) {
    throw new Error('Invalid timeframe catalogue');
  }
  const timeframes = value.timeframes.map((entry) => {
    if (!isObject(entry) || !isString(entry.id) || !isString(entry.label) || !Number.isInteger(entry.seconds)) {
      throw new Error('Invalid timeframe');
    }
    return entry as unknown as { id: string; label: string; seconds: number };
  });
  if (!timeframes.some((entry) => entry.id === value.default)) throw new Error('Default timeframe missing from catalogue');
  return { ...value, timeframes } as unknown as MarketTimeframes;
}

function validateBudget(value: unknown): ProviderBudgetStatus {
  if (!isObject(value) || typeof value.enabled !== 'boolean' ||
      !(value.status === undefined || isString(value.status)) ||
      !(value.daily_used === undefined || isNullableNumber(value.daily_used)) ||
      !(value.daily_limit === undefined || isNullableNumber(value.daily_limit)) ||
      !(value.daily_remaining === undefined || isNullableNumber(value.daily_remaining)) ||
      !(value.minute_used === undefined || isNullableNumber(value.minute_used)) ||
      !(value.minute_limit === undefined || isNullableNumber(value.minute_limit)) ||
      !(value.exhausted === undefined || typeof value.exhausted === 'boolean')) {
    throw new Error('Invalid provider budget');
  }
  return value as unknown as ProviderBudgetStatus;
}

function validateRequestMetrics(value: unknown): ProviderRequestMetrics {
  const counters = ['requests', 'cache_hits', 'coalesced', 'budget_denied', 'market_closed_skips', 'failures'] as const;
  if (!isObject(value) || counters.some((field) => !Number.isInteger(value[field])) ||
      !isNullableTimestamp(value.last_request_at) || !isNullableString(value.last_error_type)) {
    throw new Error('Invalid provider request metrics');
  }
  return value as unknown as ProviderRequestMetrics;
}

function validateDataSources(value: unknown): MarketDataSources {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !Array.isArray(value.providers)) {
    throw new Error('Invalid market data sources');
  }
  const providers = value.providers.map((entry): MarketDataSource => {
    if (!isObject(entry) || !isString(entry.provider) || !['crypto', 'forex'].includes(String(entry.market)) ||
        !isString(entry.availability) || typeof entry.requires_api_key !== 'boolean' ||
        !Array.isArray(entry.timeframes) || !entry.timeframes.every(isString) ||
        typeof entry.metered !== 'boolean' || !isString(entry.note) ||
        !(entry.market_session === undefined || isObject(entry.market_session)) ||
        !(entry.budget === undefined || isObject(entry.budget)) ||
        !(entry.request_metrics === undefined || isObject(entry.request_metrics))) {
      throw new Error('Invalid market data source');
    }
    return {
      ...entry,
      market_session: entry.market_session ? validateForexSession(entry.market_session) : undefined,
      budget: entry.budget ? validateBudget(entry.budget) : undefined,
      request_metrics: entry.request_metrics ? validateRequestMetrics(entry.request_metrics) : undefined,
    } as unknown as MarketDataSource;
  });
  return { checked_at: value.checked_at as string, providers };
}

const PREDICTION_DIRECTIONS: PredictionDirection[] = ['UP', 'DOWN', 'SIDEWAYS'];

function validatePrediction(value: unknown): MarketPrediction {
  if (!isObject(value) || !isString(value.symbol) || !isString(value.market_type) ||
      !isNullableString(value.prediction_id) || !isNullableString(value.asset_name) ||
      !PREDICTION_DIRECTIONS.includes(value.direction as PredictionDirection) ||
      !PREDICTION_DIRECTIONS.includes(value.prediction_15m as PredictionDirection) ||
      !PREDICTION_DIRECTIONS.includes(value.prediction_1h as PredictionDirection) ||
      !PREDICTION_DIRECTIONS.includes(value.trend_4h as PredictionDirection) ||
      !isString(value.confidence_method) || !isString(value.bullish_scenario) ||
      !isString(value.bearish_scenario) || !isTimestamp(value.generated_at) ||
      !isTimestamp(value.expires_at) || !isStringRecord(value.data_sources) ||
      !isStringRecord(value.data_as_of) || !Array.isArray(value.reasons) ||
      !value.reasons.every(isString) || !isNullableNumber(value.rank) ||
      !isNullableNumber(value.confidence) || !isNullableNumber(value.momentum_strength) ||
      !isNullableNumber(value.reversal_risk) || !isNullableNumber(value.raw_confidence) ||
      !isNullableNumber(value.price) || !isNullableNumber(value.change_24h_percent) ||
      !isNullableNumber(value.support) || !isNullableNumber(value.resistance) ||
      !isNullableTimestamp(value.candle_close) ||
      (value.confidence !== null && ((value.confidence as number) < 0 || (value.confidence as number) > 1)) ||
      (value.reversal_risk !== null && ((value.reversal_risk as number) < 0 || (value.reversal_risk as number) > 1)) ||
      !(value.expected_range === null || isObject(value.expected_range)) ||
      !(value.cross_check === null || isObject(value.cross_check))) {
    throw new Error('Invalid market prediction');
  }
  const range = value.expected_range;
  if (range && (!isNullableNumber(range.low) || !isNullableNumber(range.high) || !isString(range.basis))) {
    throw new Error('Invalid prediction range');
  }
  const crossCheck = value.cross_check;
  if (crossCheck && (!isString(crossCheck.provider) || !isNullableNumber(crossCheck.price) ||
      !isNullableNumber(crossCheck.discrepancy_percent) || typeof crossCheck.consistent !== 'boolean')) {
    throw new Error('Invalid prediction cross-check');
  }
  return value as unknown as MarketPrediction;
}

function validatePredictionOverview(value: unknown): PredictionOverview {
  if (!isObject(value) || !Array.isArray(value.items) || !Number.isInteger(value.count) ||
      !Array.isArray(value.benchmarks) || !value.benchmarks.every(isString) ||
      !isNullableTimestamp(value.last_updated) || !isString(value.note) || !isObject(value.calibration) ||
      !isNullableString(value.calibration.generated_at) || !Array.isArray(value.calibration.symbols) ||
      typeof value.calibration.available !== 'boolean') {
    throw new Error('Invalid prediction overview');
  }
  return { ...value, items: value.items.map(validatePrediction) } as unknown as PredictionOverview;
}

function validatePredictionHistory(value: unknown): PredictionHistory {
  if (!isObject(value) || !isString(value.symbol) || !Array.isArray(value.items) ||
      !Number.isInteger(value.limit) || !Number.isInteger(value.count) || !isTimestamp(value.checked_at)) {
    throw new Error('Invalid prediction history');
  }
  return { ...value, items: value.items.map(validatePrediction) } as unknown as PredictionHistory;
}

const HORIZON_KEYS: HorizonKey[] = ['1h', '4h', '24h'];
const HORIZON_DIRECTIONS: HorizonDirection[] = ['BULLISH', 'BEARISH', 'SIDEWAYS', 'UNCERTAIN'];
const HORIZON_STATUSES = ['pending', 'evaluated', 'unavailable'];

function validateHorizonPrediction(value: unknown): HorizonPrediction {
  if (!isObject(value) || !isString(value.symbol) || !isString(value.market_type) ||
      !HORIZON_KEYS.includes(value.horizon as HorizonKey) ||
      !HORIZON_DIRECTIONS.includes(value.direction as HorizonDirection) ||
      !isString(value.score_method) || !isString(value.probability_method) ||
      !isString(value.regime) || !isString(value.model_version) ||
      !isString(value.strategy_version) || !isTimestamp(value.decision_time) ||
      !isTimestamp(value.generated_at) || !isTimestamp(value.matures_at) ||
      !isNumber(value.structural_score) || value.structural_score < 0 || value.structural_score > 1 ||
      !(value.calibrated_probability === null || isNumber(value.calibrated_probability)) ||
      !(value.win_probability === null || isNumber(value.win_probability)) ||
      !isObject(value.features) || !isStringRecord(value.data_as_of) ||
      !Array.isArray(value.reasons) || !value.reasons.every(isString) ||
      !HORIZON_STATUSES.includes(value.status as string) ||
      !isNullableString(value.prediction_id) || !isNullableTimestamp(value.evaluated_at) ||
      !(value.outcome_direction === null || HORIZON_DIRECTIONS.includes(value.outcome_direction as HorizonDirection)) ||
      !isNullableNumber(value.outcome_return_pct) || !isNullableNumber(value.outcome_price) ||
      !(value.correct === null || typeof value.correct === 'boolean')) {
    throw new Error('Invalid horizon prediction');
  }
  return value as unknown as HorizonPrediction;
}

function validateHorizonOverview(value: unknown): HorizonOverview {
  if (!isObject(value) || !Array.isArray(value.items) || !Number.isInteger(value.count) ||
      !Array.isArray(value.symbols) || !value.symbols.every(isString) ||
      !Array.isArray(value.benchmarks) || !value.benchmarks.every(isString) ||
      !Array.isArray(value.horizons) || !value.horizons.every((item) => HORIZON_KEYS.includes(item as HorizonKey)) ||
      !isString(value.model_version) || !isString(value.strategy_version) ||
      !isObject(value.probability) || typeof value.probability.available !== 'boolean' ||
      !isString(value.probability.note) || !isString(value.note)) {
    throw new Error('Invalid horizon overview');
  }
  return { ...value, items: value.items.map(validateHorizonPrediction) } as unknown as HorizonOverview;
}

function validatePredictionPerformance(value: unknown): PredictionPerformance {
  if (!isObject(value) || !isObject(value.overall) || !isTimestamp(value.checked_at) ||
      !isObject(value.filters) || !isString(value.note) || !isString(value.model_version) ||
      !isString(value.strategy_version) || !Number.isInteger(value.overall.evaluated) ||
      !Number.isInteger(value.overall.total_predictions) ||
      !(value.overall.directional_accuracy === null || isNumber(value.overall.directional_accuracy)) ||
      !isObject(value.overall.confusion_matrix) || !isObject(value.overall.per_class) ||
      !isObject(value.overall.calibration)) {
    throw new Error('Invalid prediction performance');
  }
  return value as unknown as PredictionPerformance;
}

export interface CandleQuery {
  timeframe?: string;
  limit?: number;
  market?: 'crypto' | 'forex' | 'auto';
  start?: string;
  end?: string;
  indicators?: boolean;
  signals?: boolean;
}

export interface SignalQuery {
  limit?: number;
  offset?: number;
  direction?: Decision;
  status?: SignalStatus;
  symbol?: string;
  market_type?: 'crypto' | 'forex';
  from?: string;
  until?: string;
  view?: 'live' | 'history';
  include_wait?: boolean;
}

export interface RequestOptions { signal?: AbortSignal; }

// Read APIs are GET-only. Only authentication, user administration, and the
// explicitly analysed mutation endpoints use POST/PATCH, always with CSRF.
const PERP_EXCHANGES = new Set(['binance', 'bybit', 'okx', 'hyperliquid']);

function validatePerpHealthItem(value: unknown): PerpProviderHealth {
  if (!isObject(value) || !PERP_EXCHANGES.has(String(value.exchange)) || !isString(value.availability) ||
      !isNullableTimestamp(value.last_attempt_at) || !isNullableTimestamp(value.last_success_at) ||
      !isNullableString(value.last_error_type) || !Number.isInteger(value.requests) ||
      !Number.isInteger(value.cache_hits) || !Number.isInteger(value.coalesced) ||
      !Number.isInteger(value.rate_limited) || !Array.isArray(value.limitations) ||
      !value.limitations.every(isString) || !isObject(value.capabilities) ||
      !Object.values(value.capabilities).every(isString)) throw new Error('Invalid perpetual provider health');
  return value as unknown as PerpProviderHealth;
}

function validatePerpFeature(value: unknown): PerpFeatureRow {
  const numbers = ['last_price', 'mark_price', 'price_change_24h_percent', 'quote_volume_24h',
    'funding_rate', 'funding_interval_hours', 'funding_rate_8h', 'open_interest_base',
    'oi_change_ratio', 'volume_expansion_ratio', 'liquidation_notional_24h',
    'taker_buy_sell_imbalance', 'spread_bps', 'depth_usd', 'orderbook_imbalance', 'rank_score'] as const;
  if (!isObject(value) || !isString(value.contract_id) || !PERP_EXCHANGES.has(String(value.exchange)) ||
      !isString(value.native_symbol) || !isString(value.underlying) || !isString(value.quote_currency) ||
      !isString(value.margin_type) || typeof value.eligible !== 'boolean' || typeof value.enriched !== 'boolean' ||
      !Array.isArray(value.reasons) || !value.reasons.every(isString) ||
      !Array.isArray(value.warnings) || !value.warnings.every(isString) ||
      !isNullableTimestamp(value.source_timestamp) || !isTimestamp(value.fetched_at) ||
      numbers.some((field) => !isNullableNumber(value[field]))) throw new Error('Invalid perpetual feature');
  return value as unknown as PerpFeatureRow;
}

function validatePerpMovers(value: unknown): PerpMoversResponse {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !Number.isInteger(value.limit) ||
      !isObject(value.rankings) || !Array.isArray(value.providers) || !isObject(value.counts) ||
      !isObject(value.settings)) throw new Error('Invalid perpetual rankings');
  const rankings: Record<string, PerpFeatureRow[]> = {};
  for (const [name, rows] of Object.entries(value.rankings)) {
    if (!Array.isArray(rows)) throw new Error('Invalid perpetual ranking bucket');
    rankings[name] = rows.map(validatePerpFeature);
  }
  for (const [name, count] of Object.entries(value.counts)) {
    if (!isString(name) || !Number.isInteger(count)) throw new Error('Invalid perpetual count');
  }
  return { checked_at: value.checked_at, limit: value.limit as number, rankings,
    providers: value.providers.map(validatePerpHealthItem),
    counts: value.counts as Record<string, number>,
    settings: value.settings as Record<string, string | number> };
}

function validatePerpCompare(value: unknown): PerpCompareResponse {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !Array.isArray(value.groups) ||
      !isString(value.note)) throw new Error('Invalid perpetual comparison');
  const groups = value.groups.map((group) => {
    if (!isObject(group) || !isString(group.underlying) || typeof group.comparable !== 'boolean' ||
        !Array.isArray(group.reasons) || !group.reasons.every(isString) ||
        !isNullableNumber(group.median_price) || !isNullableNumber(group.max_divergence_pct) ||
        !isNullableNumber(group.timestamp_skew_seconds) || !Array.isArray(group.prices) ||
        !Array.isArray(group.notes) || !group.notes.every(isString)) throw new Error('Invalid comparison group');
    const prices = group.prices.map((row) => {
      if (!isObject(row) || !PERP_EXCHANGES.has(String(row.exchange)) || !isString(row.contract_id) ||
          !isString(row.native_symbol) || !isString(row.quote_currency) || !isNullableNumber(row.price) ||
          !isNullableTimestamp(row.source_timestamp) || !isTimestamp(row.fetched_at) ||
          typeof row.stale !== 'boolean' || !isNullableNumber(row.price_divergence_pct)) {
        throw new Error('Invalid comparison price');
      }
      return row;
    });
    return { ...group, prices };
  });
  return { checked_at: value.checked_at, groups, note: value.note } as unknown as PerpCompareResponse;
}

function validatePerpDetail(value: unknown): PerpContractDetail {
  if (!isObject(value) || !isTimestamp(value.checked_at) || !isObject(value.contract) ||
      !isObject(value.ticker) || !(value.orderbook === null || isObject(value.orderbook)) ||
      !isObject(value.eligibility) || !isObject(value.derivatives) || !isObject(value.capabilities) ||
      !Array.isArray(value.limitations) || !value.limitations.every(isString) ||
      !(value.explanation === null || (isObject(value.explanation) && isString(value.explanation.catalyst_text) &&
        Array.isArray(value.explanation.measured_evidence) && Array.isArray(value.explanation.interpretation)))) {
    throw new Error('Invalid perpetual detail');
  }
  return { ...value, features: validatePerpFeature(value.features) } as unknown as PerpContractDetail;
}

function validatePerpCandidate(value: unknown): PerpCandidateAssessment {
  if (!isObject(value) || typeof value.research_only !== 'boolean' || !isString(value.disclaimer) ||
      !isString(value.contract_id) || !PERP_EXCHANGES.has(String(value.exchange)) ||
      !isString(value.native_symbol) || !isString(value.underlying) ||
      !['LONG', 'SHORT', 'WAIT'].includes(String(value.direction)) || !isString(value.reason) ||
      !isString(value.confidence) || !isTimestamp(value.generated_at) ||
      !Array.isArray(value.missing_data_warnings) || !value.missing_data_warnings.every(isString) ||
      !isNullableNumber(value.entry_low) || !isNullableNumber(value.entry_high) ||
      !isNullableNumber(value.stop_loss) || !isNullableNumber(value.stop_anchor) ||
      !isNullableString(value.structural_invalidation) || !isNullableNumber(value.margin_requirement) ||
      !isObject(value.liquidity_zones) || !Array.isArray(value.targets) ||
      !isObject(value.reward_risk) || !isObject(value.leverage) ||
      !isObject(value.loss_at_stop) || !isObject(value.costs) || !isObject(value.liquidation)) {
    throw new Error('Invalid perpetual candidate assessment');
  }
  const explanation = value.explanation;
  if (!(explanation === null || (isObject(explanation) && isString(explanation.catalyst_text) &&
      isString(explanation.catalyst_status) && Array.isArray(explanation.measured_evidence) &&
      explanation.measured_evidence.every(isString) && Array.isArray(explanation.interpretation) &&
      explanation.interpretation.every(isString) && Array.isArray(explanation.data_warnings) &&
      explanation.data_warnings.every(isString) && Array.isArray(explanation.catalyst_references)))) {
    throw new Error('Invalid perpetual candidate explanation');
  }
  const targets = value.targets.map((target) => {
    if (!isObject(target) || !isString(target.label) || !isNullableNumber(target.price) ||
        !isNullableString(target.source) || !isNullableNumber(target.gross_reward_risk) ||
        !isNullableNumber(target.net_reward_risk) || !isNullableNumber(target.underlying_move_percent) ||
        !isNullableNumber(target.gross_leveraged_return_on_margin_percent) ||
        !isNullableNumber(target.net_return_on_margin_percent) ||
        !isNullableNumber(target.estimated_net_profit)) {
      throw new Error('Invalid perpetual candidate target');
    }
    return target;
  });
  return { ...value, explanation, targets } as unknown as PerpCandidateAssessment;
}

const BILLING_REASONS = ['admin', 'staff_account', 'subscription', 'trial',
  'email_verification_required', 'free'];
const PAYMENT_STATUSES = ['pending', 'verified', 'confirmed', 'expired', 'failed', 'rejected'];
const WITHDRAWAL_STATUSES = ['requested', 'approved', 'paid', 'rejected'];
const COMMISSION_STATUSES = ['pending', 'approved', 'rejected', 'paid', 'reversed'];
const REFERRAL_STATUSES = ['pending', 'confirmed', 'rejected'];

function validateBalance(value: unknown): CommissionBalance {
  if (!isObject(value) || ['earned_usd_cents', 'paid_usd_cents', 'reserved_usd_cents',
      'available_usd_cents'].some((field) => !Number.isInteger(value[field]) || (value[field] as number) < 0)) {
    throw new Error('Invalid commission balance');
  }
  return value as unknown as CommissionBalance;
}

function validatePlan(value: unknown) {
  if (!isObject(value) || !isString(value.name) || !Number.isInteger(value.price_usd_cents) ||
      !isString(value.currency) || !Number.isInteger(value.trial_days) ||
      !Number.isInteger(value.subscription_days) || !Number.isInteger(value.commission_rate_bps)) {
    throw new Error('Invalid billing plan');
  }
  return value;
}

function validateBillingStatus(value: unknown): BillingStatus {
  if (!isObject(value) || !isObject(value.entitlement) || !isObject(value.provider)) {
    throw new Error('Invalid billing status');
  }
  if (value.email !== undefined && value.email !== null) validateEmailVerificationStatus(value.email);
  const entitlement = value.entitlement;
  if (typeof entitlement.premium !== 'boolean' || !BILLING_REASONS.includes(String(entitlement.reason)) ||
      !(entitlement.account_kind === null || entitlement.account_kind === 'self' || entitlement.account_kind === 'provisioned') ||
      !isNullableTimestamp(entitlement.trial_ends_at) || !isNullableString(entitlement.subscription_status) ||
      !isNullableTimestamp(entitlement.subscription_ends_at) || !isNullableString(entitlement.referral_code) ||
      !isNullableString(entitlement.referred_by_user_id)) {
    throw new Error('Invalid billing entitlement');
  }
  validatePlan(value.plan);
  const subscription = value.subscription;
  if (!(subscription === null || (isObject(subscription) && isString(subscription.plan) &&
      isString(subscription.status) && !isNullableString(subscription.current_period_end) &&
      isNullableTimestamp(subscription.current_period_end)))) {
    throw new Error('Invalid billing subscription');
  }
  if (!isString(value.provider.name) || !isString(value.provider.mode) ||
      typeof value.provider.sandbox !== 'boolean' || typeof value.provider.configured !== 'boolean') {
    throw new Error('Invalid billing provider');
  }
  validateBalance(value.commission_balance);
  return value as unknown as BillingStatus;
}

function validateBillingPlans(value: unknown): BillingPlans {
  if (!isObject(value) || !isObject(value.provider) || !isString(value.note)) {
    throw new Error('Invalid billing plans');
  }
  validatePlan(value.plan);
  return value as unknown as BillingPlans;
}

function validatePayment(value: unknown): BillingPayment {
  if (!isObject(value) || !isString(value.payment_id) || !isString(value.user_id) ||
      !isString(value.provider) || !isString(value.provider_payment_id) ||
      !Number.isInteger(value.amount_usd_cents) || !isString(value.currency) ||
      !PAYMENT_STATUSES.includes(String(value.status)) || !isTimestamp(value.created_at) ||
      !isNullableTimestamp(value.verified_at)) {
    throw new Error('Invalid billing payment');
  }
  return value as unknown as BillingPayment;
}

function validateCheckout(value: unknown): BillingCheckout {
  if (!isObject(value) || !isObject(value.payment) || !isString(value.invoice_id) ||
      !isString(value.provider) || typeof value.sandbox !== 'boolean' ||
      !Number.isInteger(value.amount_usd_cents) || !isString(value.currency) ||
      !isString(value.note)) {
    throw new Error('Invalid checkout response');
  }
  validatePayment(value.payment);
  return value as unknown as BillingCheckout;
}

function validateWebhookResult(value: unknown): BillingWebhookResult {
  if (!isObject(value) || typeof value.ok !== 'boolean' || !isString(value.outcome)) {
    throw new Error('Invalid payment confirmation');
  }
  return value as unknown as BillingWebhookResult;
}

function validateCommission(value: unknown): BillingCommission {
  if (!isObject(value) || !isString(value.commission_id) || !isString(value.payment_id) ||
      !isString(value.referral_id) || !isString(value.referrer_user_id) ||
      !isString(value.referred_user_id) || !Number.isInteger(value.amount_usd_cents) ||
      !Number.isInteger(value.rate_bps) || !COMMISSION_STATUSES.includes(String(value.status)) ||
      !isTimestamp(value.earned_at) || !isNullableTimestamp(value.paid_at) ||
      !isNullableString(value.withdrawal_id)) {
    throw new Error('Invalid commission');
  }
  return value as unknown as BillingCommission;
}

function validateAdminReferral(value: unknown): AdminReferral {
  if (!isObject(value) || !isString(value.referral_id) || !isString(value.referrer_user_id) ||
      !isString(value.referred_user_id) || !isString(value.referral_code) ||
      !isTimestamp(value.created_at) || !REFERRAL_STATUSES.includes(String(value.status)) ||
      !isString(value.risk_flags) || !isNullableTimestamp(value.reviewed_at) ||
      !isNullableString(value.reviewed_by) || !isNullableString(value.note)) {
    throw new Error('Invalid referral review record');
  }
  return value as unknown as AdminReferral;
}

function validateReferralSummary(value: unknown): ReferralSummary {
  if (!isObject(value) || !isNullableString(value.referral_code) ||
      !Array.isArray(value.referrals) || !Array.isArray(value.commissions)) {
    throw new Error('Invalid referral summary');
  }
  const referrals = value.referrals.map((item): ReferralSummary['referrals'][number] => {
    if (!isObject(item) || !isString(item.referral_id) || !isString(item.referred_user_id) ||
        !isString(item.created_at) || !Number.isInteger(item.earned_usd_cents)) {
      throw new Error('Invalid referral');
    }
    return item as unknown as ReferralSummary['referrals'][number];
  });
  validateBalance(value.commission_balance);
  return { referral_code: value.referral_code as string | null,
    referrals, commissions: value.commissions.map(validateCommission),
    commission_balance: value.commission_balance as CommissionBalance } as ReferralSummary;
}

function validateWithdrawal(value: unknown): Withdrawal {
  if (!isObject(value) || !isString(value.withdrawal_id) || !isString(value.user_id) ||
      !Number.isInteger(value.amount_usd_cents) || !isString(value.currency) ||
      !isString(value.address) || !WITHDRAWAL_STATUSES.includes(String(value.status)) ||
      !isTimestamp(value.requested_at) || !isNullableTimestamp(value.decided_at) ||
      !isNullableString(value.payout_reference) || !isNullableString(value.note)) {
    throw new Error('Invalid withdrawal');
  }
  return value as unknown as Withdrawal;
}

function validateWithdrawalList(value: unknown): WithdrawalList {
  if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid withdrawal list');
  validateBalance(value.commission_balance);
  return { items: value.items.map(validateWithdrawal),
    commission_balance: value.commission_balance as CommissionBalance };
}

function validateRegistration(value: unknown): RegistrationSession {
  const session = validateAuthLogin(value);
  if (!isObject(value) || !(value.trial_ends_at === null || value.trial_ends_at === undefined ||
      isNullableTimestamp(value.trial_ends_at)) || !isString(value.referral_code)) {
    throw new Error('Invalid registration response');
  }
  if (!(value.email === undefined || value.email === null || isString(value.email)) ||
      !(value.email_verified === undefined || typeof value.email_verified === 'boolean')) {
    throw new Error('Invalid registration response');
  }
  return { ...session, trial_ends_at: (value.trial_ends_at as string | null | undefined) ?? null,
    referral_code: value.referral_code,
    email: (value.email as string | null | undefined) ?? null,
    email_verified: value.email_verified === true,
    email_verification: (value.email_verification as RegistrationSession['email_verification']) ?? null,
  } as RegistrationSession;
}

function validateEmailVerificationStatus(value: unknown): EmailVerificationStatus {
  if (!isObject(value) || !isNullableString(value.email) ||
      typeof value.verified !== 'boolean' || !isNullableTimestamp(value.verified_at) ||
      !isNullableTimestamp(value.pending_until)) {
    throw new Error('Invalid email verification status');
  }
  return value as unknown as EmailVerificationStatus;
}

function validateVerificationDelivery(value: unknown): VerificationDelivery {
  if (!isObject(value) || typeof value.verified !== 'boolean' || !isString(value.delivery) ||
      !isNullableString(value.email)) {
    throw new Error('Invalid verification delivery');
  }
  return value as unknown as VerificationDelivery;
}

function validateOkMessage(value: unknown): { ok: boolean; message: string } {
  if (!isObject(value) || value.ok !== true || !isString(value.message)) {
    throw new Error('Invalid password recovery response');
  }
  return value as unknown as { ok: boolean; message: string };
}

export const api = {
  authSession: () => getJson<AuthSession>('/auth/session', validateAuthSession),
  authLogin: (username: string, password: string) => postJson('/auth/login', { username, password }, validateAuthLogin),
  authRegister: (body: { username: string; password: string; email: string; referral_code?: string }) =>
    postJson('/auth/register', body, validateRegistration),
  authVerifyEmail: (token: string) =>
    postJson('/auth/verify-email', { token }, (value) => {
      if (!isObject(value) || value.verified !== true) throw new Error('Invalid verification response');
      return value as unknown as { verified: boolean; email: string | null; verified_at: string | null };
    }),
  authForgotPassword: (email: string) =>
    postJson('/auth/password/forgot', { email }, validateOkMessage),
  authResetPassword: (token: string, newPassword: string) =>
    postJson('/auth/password/reset', { token, new_password: newPassword }, validateOkMessage),
  authLogout: (csrfToken: string) => postJson('/auth/logout', {}, (value) => {
    if (!isObject(value) || value.ok !== true) throw new Error('Invalid logout response');
    return true;
  }, csrfToken),
  authUsers: (options: RequestOptions = {}) => getJson<AuthUser[]>('/auth/users', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid user list');
    return value.items.map(validateAuthUser);
  }, undefined, options.signal),
  authAudit: (limit = 100, options: RequestOptions = {}) => getJson<AuditEntry[]>('/auth/audit', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid audit log');
    return value.items.map(validateAuditEntry);
  }, { limit }, options.signal),
  authCreateUser: (body: { username: string; password: string; role: 'admin' | 'viewer' }, csrfToken: string) =>
    postJson('/auth/users', body, validateAuthUser, csrfToken),
  authUpdateUser: (userId: string, body: { role?: 'admin' | 'viewer'; active?: boolean }, csrfToken: string) =>
    patchJson(`/auth/users/${encodeURIComponent(userId)}`, body, validateAuthUser, csrfToken),
  instruments: (query?: string, options: RequestOptions = {}) => getJson('/instruments', (value) => {
    if (!Array.isArray(value)) throw new Error('Invalid instrument list');
    return value.map(validateInstrument);
  }, query ? { query } : undefined, options.signal),
  cryptoTop: (limit = 8) => getJson('/instruments/crypto/top', (value) => {
    if (!Array.isArray(value)) throw new Error('Invalid crypto list');
    return value.map(validateInstrument);
  }, { limit }),
  cryptoSearch: (query: string, options: RequestOptions = {}) => getJson<Instrument[]>('/instruments/crypto/search', (value) => {
    if (!Array.isArray(value)) throw new Error('Invalid crypto search results');
    return value.map(validateInstrument);
  }, { query }, options.signal, 35_000),
  cryptoResolution: (coinId: string, options: RequestOptions = {}) =>
    getJson<Instrument>(`/instruments/crypto/${encodeURIComponent(coinId)}/resolution`, validateInstrument, undefined, options.signal),
  cryptoListings: (coinId: string, options: RequestOptions = {}) => getJson<Instrument[]>(
    `/instruments/crypto/${encodeURIComponent(coinId)}/listings`, (value) => {
      if (!Array.isArray(value)) throw new Error('Invalid Binance listing results');
      return value.map(validateInstrument);
    }, undefined, options.signal),
  latestSignals: (limit = 5) => getJson<Page<SignalRecord>>('/signals/latest',
    (value) => validatePage(value, validateSignal), { limit }),
  signals: (query: SignalQuery = {}, options: RequestOptions = {}) =>
    getJson<Page<SignalRecord>>('/signals', (value) => validatePage(value, validateSignal),
      { ...query, include_wait: query.include_wait === undefined ? undefined : String(query.include_wait) }, options.signal),
  signalAnalytics: (options: RequestOptions = {}) =>
    getJson<SignalAnalyticsResponse>('/signals/analytics', validateSignalAnalytics, undefined, options.signal),
  signalDiagnostics: (options: RequestOptions = {}) =>
    getJson<SignalScanDiagnostics>('/signals/diagnostics', validateScanDiagnostics, undefined, options.signal),
  scanner: (market?: ScannerAssetClass | 'all', options: RequestOptions = {}) =>
    getJson<ScannerResponse>('/scanner', validateScanner,
      { market: market && market !== 'all' ? market : undefined }, options.signal),
  marketCollection: (market?: ScannerAssetClass, limit?: number, options: RequestOptions = {}) =>
    getJson<MarketCollectionResponse>('/market/collection', validateMarketCollection,
      { market, limit }, options.signal),
  signalDetail: (signalId: string, options: RequestOptions = {}) =>
    getJson<SignalDetail>(`/signals/${encodeURIComponent(signalId)}`, validateSignalDetail, undefined, options.signal),
  marketQuotes: (symbols: string[], market: 'crypto' | 'forex' | 'auto' = 'auto', options: RequestOptions = {}) =>
    getJson<QuoteResponse>('/market/quotes', validateQuotes,
      { symbols: symbols.join(','), market }, options.signal),
  marketSnapshots: (instrumentIds: string[], options: RequestOptions = {}) =>
    getJson<MarketSnapshot[]>('/market/snapshots', validateMarketSnapshots,
      { instrument_ids: instrumentIds.join(',') }, options.signal),
  marketStatus: () => getJson('/market/status', validateMarketStatus),
  marketMovers: (limit = 5, options: RequestOptions = {}) =>
    getJson<MarketMovers>('/market/movers', validateMarketMovers, { limit }, options.signal),
  marketTimeframes: (options: RequestOptions = {}) =>
    getJson<MarketTimeframes>('/market/timeframes', validateTimeframes, undefined, options.signal),
  marketDataSources: (options: RequestOptions = {}) =>
    getJson<MarketDataSources>('/market/data-sources', validateDataSources, undefined, options.signal),
  marketCandles: (symbol: string, query: CandleQuery = {}, options: RequestOptions = {}) =>
    getJson<CandleResponse>(`/market/candles/${encodeURIComponent(symbol.trim().replaceAll('/', '-'))}`,
      validateCandles, {
        timeframe: query.timeframe,
        limit: query.limit,
        market: query.market,
        start: query.start,
        end: query.end,
        indicators: query.indicators === undefined ? undefined : String(query.indicators),
        signals: query.signals === undefined ? undefined : String(query.signals),
      }, options.signal, 15_000),
  predictions: (options: RequestOptions = {}) =>
    getJson<PredictionOverview>('/predictions', validatePredictionOverview, undefined, options.signal),
  predictionHistory: (symbol: string, limit = 50, options: RequestOptions = {}) =>
    getJson<PredictionHistory>(`/predictions/${encodeURIComponent(symbol.trim().replaceAll('/', '-').replaceAll(' ', ''))}/history`,
      validatePredictionHistory, { limit }, options.signal),
  horizonPredictions: (options: RequestOptions = {}) =>
    getJson<HorizonOverview>('/predictions/horizons', validateHorizonOverview, undefined, options.signal),
  predictionHorizonHistory: (params: { symbol?: string; horizon?: string; direction?: string; status?: string; limit?: number } = {}, options: RequestOptions = {}) =>
    getJson<HorizonHistory>('/predictions/history', (value) => {
      if (!isObject(value) || !Array.isArray(value.items) || !Number.isInteger(value.count) ||
          !isObject(value.filters) || !isTimestamp(value.checked_at)) {
        throw new Error('Invalid prediction horizon history');
      }
      return { ...value, items: value.items.map(validateHorizonPrediction) } as unknown as HorizonHistory;
    }, params, options.signal),
  horizonHistory: (symbol: string, params: { horizon?: string; limit?: number } = {}, options: RequestOptions = {}) =>
    getJson(`/predictions/horizons/${encodeURIComponent(symbol.trim().replaceAll('/', '-').replaceAll(' ', ''))}/history`,
      (value) => {
        if (!isObject(value) || !isString(value.symbol) || !Array.isArray(value.items)) {
          throw new Error('Invalid horizon history');
        }
        return { ...value, items: value.items.map(validateHorizonPrediction) };
      }, params, options.signal),
  predictionPerformance: (params: { symbol?: string; horizon?: string; limit?: number } = {}, options: RequestOptions = {}) =>
    getJson<PredictionPerformance>('/predictions/performance', validatePredictionPerformance,
      params, options.signal),
  operationalHealth: () => getJson<OperationalHealth>('/health', validateOperationalHealth),
  newsStatus: () => getJson('/news/status', validateNewsStatus),
  newsEvents: (params: { instrument_id?: string; category?: string; risk_level?: string; freshness?: 'fresh' | 'stale'; limit?: number; offset?: number } = {}, options: RequestOptions = {}) =>
    getJson('/news/events', (value) => validatePage(value, validateNewsEvent), { ...params }, options.signal),
  whaleHealth: () => getJson('/whales/health', validateWhaleHealth),
  whaleEvents: (params: { exchange?: WhaleExchange; event_kind?: WhaleEventKind; wallet?: string; instrument?: string; alerts_only?: boolean; limit?: number; offset?: number } = {}) =>
    getJson('/whales/events', (value) => validatePage(value, validateWhaleEvent), { ...params, alerts_only: params.alerts_only === undefined ? undefined : String(params.alerts_only) }),
  whalePositions: () => getJson('/whales/positions', (value) => {
    if (!isObject(value) || !Array.isArray(value.items) || !isString(value.coverage)) throw new Error('Invalid whale positions');
    return { items: value.items.map(validateWhalePosition), coverage: value.coverage };
  }),
  whaleLookup: (params: { exchange: WhaleExchange; address: string }) =>
    getJson('/whales/lookup', (value) => {
      if (!isObject(value) || !isString(value.exchange) || !isString(value.wallet) || !Array.isArray(value.positions)) throw new Error('Invalid whale lookup');
      return { exchange: value.exchange as WhaleExchange, wallet: value.wallet,
        positions: value.positions.map(validateWhalePosition),
        coverage: isString(value.coverage) ? value.coverage : '' };
    }, { exchange: params.exchange, address: params.address }),
  whaleWallets: () => getJson('/whales/wallets', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid tracked wallets');
    return value.items.map(validateWhaleWallet);
  }),
  whaleStorage: () => getJson('/whales/storage', (value) => {
    if (!isObject(value) || !isObject(value.status) || !isObject(value.cleanup_plan) || !isObject(value.retention)) throw new Error('Invalid whale storage');
    return value as unknown as WhaleStorage;
  }),
  whaleSummaries: () => getJson('/whales/summaries', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid whale summaries');
    return value.items.map((item) => item as unknown as WhaleTradeSummary);
  }),
  addWhaleWallet: (body: { exchange: WhaleExchange; address: string; label?: string }, csrfToken: string) =>
    postJson('/whales/wallets', body, validateWhaleWallet, csrfToken),
  setWhaleWalletActive: (walletId: string, active: boolean, csrfToken: string) =>
    patchJson(`/whales/wallets/${encodeURIComponent(walletId)}`, { active }, validateWhaleWallet, csrfToken),
  perpExchanges: () => getJson('/perpetuals/exchanges', (value) => {
    if (!isObject(value) || !isTimestamp(value.checked_at) || !Array.isArray(value.items)) {
      throw new Error('Invalid perpetual exchanges');
    }
    return { checked_at: value.checked_at, note: isString(value.note) ? value.note : '',
      items: value.items.map(validatePerpHealthItem) };
  }),
  perpMovers: (limit = 10, options: RequestOptions = {}) =>
    getJson<PerpMoversResponse>('/perpetuals/movers', validatePerpMovers, { limit }, options.signal),
  perpCompare: (underlying?: string, options: RequestOptions = {}) =>
    getJson<PerpCompareResponse>('/perpetuals/compare', validatePerpCompare, { underlying }, options.signal),
  perpContractDetail: (contractId: string, options: RequestOptions = {}) =>
    getJson<PerpContractDetail>(`/perpetuals/contracts/${encodeURIComponent(contractId)}`,
      validatePerpDetail, { explanation: 'true' }, options.signal),
  perpCandidate: (contractId: string, params: { equity?: number; risk_percent?: number } = {}, options: RequestOptions = {}) =>
    getJson<PerpCandidateAssessment>(`/perpetuals/candidates/${encodeURIComponent(contractId)}`,
      validatePerpCandidate, params, options.signal),
  billingPlans: () => getJson('/billing/plans', validateBillingPlans),
  billingStatus: () => getJson('/billing/status', validateBillingStatus),
  billingReferrals: () => getJson('/billing/referrals', validateReferralSummary),
  billingWithdrawals: () => getJson('/billing/withdrawals', validateWithdrawalList),
  billingPayments: () => getJson('/billing/payments', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid payments');
    return value.items.map(validatePayment);
  }),
  billingCheckout: (csrfToken: string) => postJson('/billing/checkout', {}, validateCheckout, csrfToken),
  billingSandboxConfirm: (paymentId: string, csrfToken: string) =>
    postJson('/billing/sandbox/confirm', { payment_id: paymentId }, validateWebhookResult, csrfToken),
  billingRequestWithdrawal: (body: { amount_usd_cents: number; currency: string; address: string }, csrfToken: string) =>
    postJson('/billing/withdrawals', body, validateWithdrawal, csrfToken),
  billingAdminPayments: () => getJson('/billing/admin/payments', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid payments');
    return value.items.map(validatePayment);
  }),
  billingAdminCommissions: () => getJson('/billing/admin/commissions', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid commissions');
    return value.items.map(validateCommission);
  }),
  billingAdminReferrals: () => getJson('/billing/admin/referrals', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid referrals');
    return value.items.map(validateAdminReferral);
  }),
  billingAdminDecideReferral: (referralId: string, decision: 'confirm' | 'reject',
    note: string | undefined, csrfToken: string) =>
    postJson(`/billing/admin/referrals/${encodeURIComponent(referralId)}/${decision}`,
      { note: note ?? null }, validateAdminReferral, csrfToken),
  billingAdminDecideCommission: (commissionId: string, decision: 'approve' | 'reject',
    reason: string | undefined, csrfToken: string) =>
    postJson(`/billing/admin/commissions/${encodeURIComponent(commissionId)}/${decision}`,
      { reason: reason ?? null }, validateCommission, csrfToken),
  billingAdminReverseCommission: (commissionId: string, reason: string, csrfToken: string) =>
    postJson(`/billing/admin/commissions/${encodeURIComponent(commissionId)}/reverse`,
      { reason }, validateCommission, csrfToken),
  billingAdminRefundPayment: (paymentId: string, reason: string, csrfToken: string,
    amountUsdCents?: number) =>
    postJson(`/billing/admin/payments/${encodeURIComponent(paymentId)}/refund`,
      amountUsdCents === undefined ? { reason } : { reason, amount_usd_cents: amountUsdCents },
      validatePayment, csrfToken),
  billingResendVerification: (csrfToken: string) =>
    postJson('/billing/email/resend', {}, validateVerificationDelivery, csrfToken),
  billingAdminWithdrawals: () => getJson('/billing/admin/withdrawals', (value) => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid withdrawals');
    return value.items.map(validateWithdrawal);
  }),
  billingAdminRevealWithdrawalAddress: (withdrawalId: string) =>
    getJson(`/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/payout-address`,
      (value) => {
        if (!isObject(value) || !isString(value.withdrawal_id) || !isString(value.address)) {
          throw new Error('Invalid payout address response');
        }
        return { withdrawal_id: value.withdrawal_id, address: value.address };
      }),
  billingAdminDecideWithdrawal: (withdrawalId: string, decision: 'approve' | 'reject',
    note: string | undefined, csrfToken: string) =>
    postJson(`/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/${decision}`,
      { note: note ?? null }, validateWithdrawal, csrfToken),
  billingAdminPayWithdrawal: (withdrawalId: string, payoutReference: string,
    note: string | undefined, csrfToken: string) =>
    postJson(`/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/pay`,
      { payout_reference: payoutReference, note: note ?? null }, validateWithdrawal, csrfToken),
};
