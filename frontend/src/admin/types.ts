export type AdminRole = 'owner' | 'finance' | 'support';

export type AdminPermission =
  | 'dashboard:read'
  | 'users:read'
  | 'users:restrict'
  | 'premium:manage'
  | 'billing:manage'
  | 'audit:read'
  | 'admins:manage';

export interface AdminUser {
  user_id: string;
  username: string;
  role: 'admin';
  active: boolean;
  created_at: string;
  admin_role: AdminRole | null;
  permissions: AdminPermission[];
}

export interface AdminSession {
  user: AdminUser | null;
  csrf_token: string | null;
  expires_at?: string | null;
  permissions: AdminPermission[];
}

export interface PaymentActivity {
  verified_payments: number;
  verified_amount_usd_cents: number;
  last_30d_payments: number;
  last_30d_amount_usd_cents: number;
  pending_payments: number;
}

export interface DashboardMetrics {
  total_registered_users: number;
  active_users: number;
  new_registrations_30d: number;
  administrator_accounts: number;
  verified_users: number;
  trial_accounts: number;
  premium_subscribers: number;
  manual_premium_grants: number;
  pending_withdrawals: number;
  withdrawal_requested_count: number;
  withdrawal_requested_usd_cents: number;
  withdrawal_approved_count: number;
  withdrawal_approved_usd_cents: number;
  withdrawal_paid_count: number;
  withdrawal_paid_usd_cents: number;
  referral_commission_pending_usd_cents: number;
  referral_commission_approved_unpaid_usd_cents: number;
  payment_activity: PaymentActivity;
}

export interface AdminNotification {
  kind: string;
  severity: string;
  message: string;
}

export interface AdminDashboard {
  generated_at: string;
  financial_access?: boolean;
  metrics: DashboardMetrics;
  visitor_statistics: { available: boolean; reason: string | null };
  notifications: AdminNotification[];
}

export interface Restriction {
  restriction_id: string;
  user_id: string;
  action: 'ban' | 'suspend';
  reason: string;
  admin_id: string;
  admin_username: string;
  created_at: string;
  expires_at: string | null;
  lifted_at: string | null;
  lifted_by: string | null;
  lift_reason: string | null;
}

export interface AuditEntry {
  audit_id: string;
  occurred_at: string;
  event: string;
  actor: string | null;
  target: string | null;
  address: string | null;
  detail: string | null;
}

export interface Entitlement {
  premium: boolean;
  reason: string;
  account_kind: string | null;
  trial_ends_at: string | null;
  email_verified: boolean;
  admin_grant_until: string | null;
}

export interface UserSummary {
  user_id: string;
  username: string;
  role: 'admin' | 'viewer';
  admin_role: AdminRole | null;
  active: boolean;
  created_at: string;
  account_status: string;
  restriction: Restriction | null;
  email: string | null;
  email_verified: boolean;
  email_verified_at: string | null;
  account_kind: string | null;
  trial_ends_at: string | null;
  referral_code: string | null;
  referred_by_user_id: string | null;
  risk_status: string | null;
  risk_reason: string | null;
  financial_access?: boolean;
  subscription: { plan: string; status: string; current_period_end: string | null } | null;
  manual_grant: Record<string, unknown> | null;
  entitlement: Entitlement | null;
}

export interface UserDetail extends UserSummary {
  restrictions: Restriction[];
  audit: AuditEntry[];
  referral: Record<string, unknown> | null;
  referrals: Record<string, unknown>[];
  commissions: Record<string, unknown>[];
  commission_balance: Record<string, unknown> | null;
}

export interface UserList {
  items: UserSummary[];
  total: number;
  page: number;
  page_size: number;
}

export interface AdministratorAccount {
  user_id: string;
  username: string;
  role: 'admin' | 'viewer';
  active: boolean;
  created_at: string;
  admin_role: AdminRole | null;
  permissions: AdminPermission[];
}

export interface BillingPayment {
  payment_id: string;
  user_id: string;
  provider: string;
  provider_payment_id: string;
  amount_usd_cents: number;
  currency: string;
  status: 'pending' | 'verified' | 'failed';
  created_at: string;
  verified_at: string | null;
  refunded_at?: string | null;
  refunded_usd_cents?: number;
}

export interface AdminReferral {
  referral_id: string;
  referrer_user_id: string;
  referred_user_id: string;
  referral_code: string;
  created_at: string;
  status: 'pending' | 'confirmed' | 'rejected';
  risk_flags: string;
  reviewed_at: string | null;
  reviewed_by: string | null;
  note: string | null;
}

export interface BillingCommission {
  commission_id: string;
  payment_id: string;
  referral_id: string;
  referrer_user_id: string;
  referred_user_id: string;
  amount_usd_cents: number;
  rate_bps: number;
  status: 'pending' | 'approved' | 'rejected' | 'paid' | 'reversed';
  earned_at: string;
  paid_at: string | null;
  reversal_reason?: string | null;
  withdrawal_id: string | null;
}

export interface Withdrawal {
  withdrawal_id: string;
  user_id: string;
  amount_usd_cents: number;
  currency: string;
  address: string;
  status: 'requested' | 'approved' | 'paid' | 'rejected';
  requested_at: string;
  decided_at: string | null;
  decided_by: string | null;
  payout_reference: string | null;
  note: string | null;
  username?: string | null;
  email?: string | null;
  available_usd_cents?: number;
  earned_usd_cents?: number;
  pending_usd_cents?: number;
  paid_usd_cents?: number;
  reserved_usd_cents?: number;
}
