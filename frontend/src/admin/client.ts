import type {
  AdminDashboard, AdminPermission, AdminReferral, AdminRole, AdminSession, AdminUser,
  AdministratorAccount, AuditEntry, BillingCommission, BillingPayment, Restriction,
  UserDetail, UserList, UserSummary, Withdrawal,
} from './types';

/**
 * Dedicated client for the independent administrator control panel.
 *
 * It talks only to the administrator endpoints and the administrator session,
 * so the admin app never depends on the main-site authentication context.
 * The server enforces every permission; the UI only hides controls.
 */
const API_BASE = (import.meta.env.VITE_API_BASE_URL?.trim() || '/api').replace(/\/+$/, '');
const REQUEST_TIMEOUT_MS = 10_000;

export class AdminApiError extends Error {
  constructor(message: string, readonly status?: number, readonly retryAfterSeconds?: number) {
    super(message);
    this.name = 'AdminApiError';
  }
}

const isObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);
const isString = (value: unknown): value is string => typeof value === 'string';
const isNullableString = (value: unknown): value is string | null => value === null || isString(value);
const isNumber = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
const isTimestamp = (value: unknown): value is string => isString(value) && Number.isFinite(Date.parse(value));
const PERMISSIONS = new Set<string>([
  'dashboard:read', 'users:read', 'users:restrict', 'premium:manage',
  'billing:manage', 'audit:read', 'admins:manage',
]);
const ADMIN_ROLES = new Set<string>(['owner', 'finance', 'support']);

function url(path: string, params?: Record<string, string | number | undefined>): string {
  const normalized = path.startsWith('/') ? path : `/${path}`;
  const target = new URL(`${API_BASE}${normalized}`, window.location.origin);
  for (const [key, value] of Object.entries(params ?? {})) {
    if (value !== undefined && value !== '') target.searchParams.set(key, String(value));
  }
  return target.toString();
}

function parseRetryAfter(response: Response): number | undefined {
  const header = response.headers.get('Retry-After');
  if (!header) return undefined;
  const seconds = Number(header);
  if (Number.isFinite(seconds) && seconds >= 0) return Math.max(1, Math.ceil(seconds));
  const date = Date.parse(header);
  if (Number.isNaN(date)) return undefined;
  return Math.max(1, Math.ceil((date - Date.now()) / 1000));
}

async function errorFrom(response: Response): Promise<AdminApiError> {
  let detail = `The API returned HTTP ${response.status}.`;
  try {
    const payload: unknown = await response.json();
    if (isObject(payload)) {
      if (isString(payload.detail)) detail = payload.detail;
      else if (Array.isArray(payload.detail) && isObject(payload.detail[0])
        && isString(payload.detail[0].msg)) detail = payload.detail[0].msg;
    }
  } catch { /* keep the generic status message */ }
  return new AdminApiError(detail, response.status, parseRetryAfter(response));
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH';
  body?: unknown;
  csrf?: string | null;
  params?: Record<string, string | number | undefined>;
  validate?: (value: unknown) => unknown;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  let response: Response;
  try {
    response = await fetch(url(path, options.params), {
      method,
      credentials: 'include',
      signal: controller.signal,
      headers: {
        Accept: 'application/json',
        ...(options.body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        ...(options.csrf ? { 'X-CSRF-Token': options.csrf } : {}),
      },
      ...(options.body !== undefined ? { body: JSON.stringify(options.body) } : {}),
    });
  } catch {
    window.clearTimeout(timeout);
    throw new AdminApiError('The administration API is unavailable. Check the connection and try again.');
  }
  try {
    if (!response.ok) throw await errorFrom(response);
    let payload: unknown;
    try {
      payload = await response.json();
    } catch {
      throw new AdminApiError('The API response was not valid JSON.');
    }
    try {
      return (options.validate ? options.validate(payload) : payload) as T;
    } catch {
      throw new AdminApiError('The API response did not match the expected schema.');
    }
  } finally {
    window.clearTimeout(timeout);
  }
}

function validateAdminUser(value: unknown): AdminUser {
  if (!isObject(value) || !isString(value.user_id) || !isString(value.username)
    || value.role !== 'admin' || typeof value.active !== 'boolean'
    || !isTimestamp(value.created_at)) throw new Error('Invalid administrator');
  const role = value.admin_role;
  if (role !== null && (!isString(role) || !ADMIN_ROLES.has(role))) throw new Error('Invalid admin role');
  if (!Array.isArray(value.permissions) || !value.permissions.every((item) => isString(item) && PERMISSIONS.has(item))) {
    throw new Error('Invalid permissions');
  }
  return value as unknown as AdminUser;
}

function validateSession(value: unknown): AdminSession {
  if (!isObject(value) || !(value.user === null || isObject(value.user))
    || !(value.csrf_token === null || isString(value.csrf_token))
    || !Array.isArray(value.permissions)
    || !value.permissions.every((item) => isString(item) && PERMISSIONS.has(item))) {
    throw new Error('Invalid administrator session');
  }
  if (value.user !== null) validateAdminUser(value.user);
  return value as unknown as AdminSession;
}

function validateRestriction(value: unknown): Restriction {
  if (!isObject(value) || !isString(value.restriction_id) || !isString(value.user_id)
    || (value.action !== 'ban' && value.action !== 'suspend') || !isString(value.reason)
    || !isString(value.admin_id) || !isString(value.admin_username) || !isTimestamp(value.created_at)
    || !isNullableString(value.expires_at) || !isNullableString(value.lifted_at)
    || !isNullableString(value.lifted_by) || !isNullableString(value.lift_reason)) {
    throw new Error('Invalid restriction');
  }
  return value as unknown as Restriction;
}

function validateAuditEntry(value: unknown): AuditEntry {
  if (!isObject(value) || !isString(value.audit_id) || !isTimestamp(value.occurred_at)
    || !isString(value.event) || !isNullableString(value.actor) || !isNullableString(value.target)
    || !isNullableString(value.address) || !isNullableString(value.detail)) {
    throw new Error('Invalid audit entry');
  }
  return value as unknown as AuditEntry;
}

function validateUserSummary(value: unknown): UserSummary {
  if (!isObject(value) || !isString(value.user_id) || !isString(value.username)
    || (value.role !== 'admin' && value.role !== 'viewer') || typeof value.active !== 'boolean'
    || !isTimestamp(value.created_at) || !isString(value.account_status)
    || !(value.restriction === null || isObject(value.restriction))
    || !(value.financial_access === undefined || typeof value.financial_access === 'boolean')
    || !(value.entitlement === undefined || value.entitlement === null || isObject(value.entitlement))) {
    throw new Error('Invalid user summary');
  }
  return value as unknown as UserSummary;
}

function validateUserList(value: unknown): UserList {
  if (!isObject(value) || !Array.isArray(value.items) || !isNumber(value.total)
    || !isNumber(value.page) || !isNumber(value.page_size)) throw new Error('Invalid user list');
  value.items.forEach(validateUserSummary);
  return value as unknown as UserList;
}

function validateUserDetail(value: unknown): UserDetail {
  validateUserSummary(value);
  const detail = value as unknown as Record<string, unknown>;
  if (!Array.isArray(detail.restrictions)) throw new Error('Invalid restriction history');
  detail.restrictions.forEach(validateRestriction);
  if (!Array.isArray(detail.audit)) throw new Error('Invalid audit history');
  detail.audit.forEach(validateAuditEntry);
  return value as unknown as UserDetail;
}

function validateItems<T>(validator: (value: unknown) => T) {
  return (value: unknown): T[] => {
    if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid list');
    return value.items.map(validator);
  };
}

function validateDashboard(value: unknown): AdminDashboard {
  if (!isObject(value) || !isObject(value.metrics) || !isObject(value.metrics.payment_activity)
    || !isObject(value.visitor_statistics) || !Array.isArray(value.notifications)) {
    throw new Error('Invalid dashboard');
  }
  const metrics = value.metrics;
  for (const field of ['total_registered_users', 'active_users', 'new_registrations_30d',
    'administrator_accounts', 'verified_users', 'trial_accounts', 'premium_subscribers',
    'manual_premium_grants', 'pending_withdrawals', 'withdrawal_requested_count',
    'withdrawal_requested_usd_cents', 'withdrawal_approved_count',
    'withdrawal_approved_usd_cents', 'withdrawal_paid_count',
    'withdrawal_paid_usd_cents', 'referral_commission_pending_usd_cents',
    'referral_commission_approved_unpaid_usd_cents']) {
    if (!isNumber(metrics[field])) throw new Error('Invalid dashboard metric');
  }
  const activity = metrics.payment_activity as Record<string, unknown>;
  for (const field of ['verified_payments', 'verified_amount_usd_cents', 'last_30d_payments',
    'last_30d_amount_usd_cents', 'pending_payments']) {
    if (!isNumber(activity[field])) throw new Error('Invalid payment metric');
  }
  if (typeof value.visitor_statistics.available !== 'boolean'
    || !isNullableString(value.visitor_statistics.reason)) throw new Error('Invalid visitor stats');
  if (!value.notifications.every((item) => isObject(item) && isString(item.kind)
    && isString(item.severity) && isString(item.message))) throw new Error('Invalid notification');
  return value as unknown as AdminDashboard;
}

function validateAdministratorAccount(value: unknown): AdministratorAccount {
  if (!isObject(value) || !isString(value.user_id) || !isString(value.username)
    || (value.role !== 'admin' && value.role !== 'viewer') || typeof value.active !== 'boolean'
    || !isTimestamp(value.created_at)
    || !(value.admin_role === null || (isString(value.admin_role) && ADMIN_ROLES.has(value.admin_role)))
    || !Array.isArray(value.permissions)) throw new Error('Invalid administrator account');
  return value as unknown as AdministratorAccount;
}

function validateRecordList(value: unknown): Record<string, unknown>[] {
  if (!isObject(value) || !Array.isArray(value.items)) throw new Error('Invalid list');
  return value.items.map((item) => {
    if (!isObject(item)) throw new Error('Invalid record');
    return item;
  });
}

export const adminApi = {
  session: () => request<AdminSession>('/admin/auth/session', { validate: validateSession }),
  login: (username: string, password: string) =>
    request<AdminSession>('/admin/auth/login', {
      method: 'POST', body: { username, password }, validate: validateSession,
    }),
  logout: (csrfToken: string) =>
    request<{ ok: boolean }>('/auth/logout', {
      method: 'POST', body: {}, csrf: csrfToken,
      validate: (value) => {
        if (!isObject(value) || value.ok !== true) throw new Error('Invalid logout response');
        return value;
      },
    }),
  dashboard: () => request<AdminDashboard>('/admin/dashboard', { validate: validateDashboard }),
  users: (params: { query?: string; status?: string; role?: string; verified?: string;
    page?: number; page_size?: number }) =>
    request<UserList>('/admin/users', { params, validate: validateUserList }),
  user: (userId: string) =>
    request<UserDetail>(`/admin/users/${encodeURIComponent(userId)}`, { validate: validateUserDetail }),
  restrict: (userId: string, body: { action: 'ban' | 'suspend'; reason: string; duration_hours?: number },
    csrfToken: string) =>
    request<Restriction>(`/admin/users/${encodeURIComponent(userId)}/restrictions`, {
      method: 'POST', body, csrf: csrfToken, validate: validateRestriction,
    }),
  unban: (userId: string, reason: string, csrfToken: string) =>
    request<Restriction>(`/admin/users/${encodeURIComponent(userId)}/unban`, {
      method: 'POST', body: { reason }, csrf: csrfToken, validate: validateRestriction,
    }),
  grantPremium: (userId: string, reason: string, durationDays: number | undefined, csrfToken: string) =>
    request<Record<string, unknown>>(`/admin/users/${encodeURIComponent(userId)}/premium/grant`, {
      method: 'POST', body: { reason, ...(durationDays ? { duration_days: durationDays } : {}) },
      csrf: csrfToken,
    }),
  revokePremium: (userId: string, reason: string, csrfToken: string) =>
    request<Record<string, unknown>>(`/admin/users/${encodeURIComponent(userId)}/premium/revoke`, {
      method: 'POST', body: { reason }, csrf: csrfToken,
    }),
  audit: (limit = 100) =>
    request<AuditEntry[]>('/auth/audit', { params: { limit }, validate: validateItems(validateAuditEntry) }),
  administrators: () =>
    request<AdministratorAccount[]>('/auth/users', {
      validate: validateItems(validateAdministratorAccount),
    }),
  createAdministrator: (body: { username: string; password: string; role: 'admin';
    admin_role: AdminRole }, csrfToken: string) =>
    request<AdministratorAccount>('/auth/users', {
      method: 'POST', body, csrf: csrfToken,
      validate: (value) => validateAdministratorAccount(value),
    }),
  updateAdministrator: (userId: string, body: { admin_role?: AdminRole; active?: boolean },
    csrfToken: string) =>
    request<AdministratorAccount>(`/auth/users/${encodeURIComponent(userId)}`, {
      method: 'PATCH', body, csrf: csrfToken,
      validate: (value) => validateAdministratorAccount(value),
    }),
  billingPayments: () =>
    request<BillingPayment[]>('/billing/admin/payments', { validate: validateRecordList as unknown as (value: unknown) => BillingPayment[] }),
  billingCommissions: () =>
    request<BillingCommission[]>('/billing/admin/commissions', { validate: validateRecordList as unknown as (value: unknown) => BillingCommission[] }),
  billingReferrals: () =>
    request<AdminReferral[]>('/billing/admin/referrals', { validate: validateRecordList as unknown as (value: unknown) => AdminReferral[] }),
  billingWithdrawals: (status?: string) =>
    request<Withdrawal[]>('/billing/admin/withdrawals', {
      params: status ? { status } : undefined,
      validate: validateRecordList as unknown as (value: unknown) => Withdrawal[],
    }),
  revealWithdrawalAddress: (withdrawalId: string) =>
    request<{ withdrawal_id: string; address: string }>(
      `/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/payout-address`, {
        validate: (value) => {
          if (typeof value !== 'object' || value === null
            || typeof (value as Record<string, unknown>).withdrawal_id !== 'string'
            || typeof (value as Record<string, unknown>).address !== 'string') {
            throw new Error('Invalid payout address response');
          }
          return value;
        },
      }),
  decideReferral: (referralId: string, decision: 'confirm' | 'reject', note: string | undefined, csrfToken: string) =>
    request<AdminReferral>(`/billing/admin/referrals/${encodeURIComponent(referralId)}/${decision}`, {
      method: 'POST', body: note ? { note } : {}, csrf: csrfToken,
    }),
  decideCommission: (commissionId: string, decision: 'approve' | 'reject', reason: string | undefined, csrfToken: string) =>
    request<BillingCommission>(`/billing/admin/commissions/${encodeURIComponent(commissionId)}/${decision}`, {
      method: 'POST', body: reason ? { reason } : {}, csrf: csrfToken,
    }),
  reverseCommission: (commissionId: string, reason: string, csrfToken: string) =>
    request<BillingCommission>(`/billing/admin/commissions/${encodeURIComponent(commissionId)}/reverse`, {
      method: 'POST', body: { reason }, csrf: csrfToken,
    }),
  refundPayment: (paymentId: string, reason: string, csrfToken: string, amountUsdCents?: number) =>
    request<BillingPayment>(`/billing/admin/payments/${encodeURIComponent(paymentId)}/refund`, {
      method: 'POST', body: amountUsdCents === undefined ? { reason } : { reason, amount_usd_cents: amountUsdCents },
      csrf: csrfToken,
    }),
  decideWithdrawal: (withdrawalId: string, decision: 'approve' | 'reject', note: string | undefined, csrfToken: string) =>
    request<Withdrawal>(`/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/${decision}`, {
      method: 'POST', body: note ? { note } : {}, csrf: csrfToken,
    }),
  payWithdrawal: (withdrawalId: string, reference: string, note: string | undefined, csrfToken: string) =>
    request<Withdrawal>(`/billing/admin/withdrawals/${encodeURIComponent(withdrawalId)}/pay`, {
      method: 'POST', body: note ? { payout_reference: reference, note } : { payout_reference: reference },
      csrf: csrfToken,
    }),
};

export type { AdminPermission };
