import { useCallback, useEffect, useState } from 'react';
import { adminApi } from '../client';
import { useAdminAuth } from '../AdminContext';
import type { AdminDashboard } from '../types';

const money = (cents: number) => `$${(cents / 100).toFixed(2)}`;

export function DashboardPage() {
  const { has } = useAdminAuth();
  const canViewFinancial = has('billing:manage');
  const [data, setData] = useState<AdminDashboard | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    adminApi.dashboard()
      .then((next) => { if (active) setData(next); })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Dashboard data could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh]);

  return <section className="panel" aria-labelledby="admin-dashboard-title">
    <div className="panel-header">
      <h2 id="admin-dashboard-title">Administration overview</h2>
      <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button>
    </div>
    {loading && <p className="page-note" role="status">Loading dashboard…</p>}
    {error && <p className="filter-validation" role="alert">{error}</p>}
    {data && <>
      <dl className="admin-metrics">
        <div><dt>Total registered users</dt><dd>{data.metrics.total_registered_users}</dd></div>
        <div><dt>Active users</dt><dd>{data.metrics.active_users}</dd></div>
        <div><dt>New registrations (30 days)</dt><dd>{data.metrics.new_registrations_30d}</dd></div>
        <div><dt>Administrator accounts</dt><dd>{data.metrics.administrator_accounts}</dd></div>
        <div><dt>Verified users</dt><dd>{data.metrics.verified_users}</dd></div>
        <div><dt>Trial accounts</dt><dd>{data.metrics.trial_accounts}</dd></div>
        <div><dt>Premium subscribers</dt><dd>{data.metrics.premium_subscribers}</dd></div>
        <div><dt>Manual premium grants</dt><dd>{data.metrics.manual_premium_grants}</dd></div>
        <div><dt>Pending withdrawals</dt><dd>{data.metrics.pending_withdrawals}</dd></div>
      </dl>

      {canViewFinancial && <>
      <h3>Withdrawal and referral finance</h3>
      <dl className="admin-metrics">
        <div><dt>Requested withdrawals</dt><dd>{data.metrics.withdrawal_requested_count} · {money(data.metrics.withdrawal_requested_usd_cents)}</dd></div>
        <div><dt>Approved but unpaid</dt><dd>{data.metrics.withdrawal_approved_count} · {money(data.metrics.withdrawal_approved_usd_cents)}</dd></div>
        <div><dt>Completed payouts</dt><dd>{data.metrics.withdrawal_paid_count} · {money(data.metrics.withdrawal_paid_usd_cents)}</dd></div>
        <div><dt>Pending commission liability</dt><dd>{money(data.metrics.referral_commission_pending_usd_cents)}</dd></div>
        <div><dt>Approved unpaid commission liability</dt><dd>{money(data.metrics.referral_commission_approved_unpaid_usd_cents)}</dd></div>
      </dl>

      <h3>Payment activity</h3>
      <dl className="admin-metrics">
        <div><dt>Verified payments</dt><dd>{data.metrics.payment_activity.verified_payments}</dd></div>
        <div><dt>Verified amount</dt><dd>{money(data.metrics.payment_activity.verified_amount_usd_cents)}</dd></div>
        <div><dt>Payments (30 days)</dt><dd>{data.metrics.payment_activity.last_30d_payments}</dd></div>
        <div><dt>Amount (30 days)</dt><dd>{money(data.metrics.payment_activity.last_30d_amount_usd_cents)}</dd></div>
        <div><dt>Pending payments</dt><dd>{data.metrics.payment_activity.pending_payments}</dd></div>
      </dl>
      </>}

      <h3>Notifications</h3>
      {data.notifications.length === 0
        ? <p className="page-note">No pending notifications.</p>
        : <ul className="admin-notifications">
          {data.notifications.map((item) => <li key={`${item.kind}-${item.message}`}>
            <span className="tag tone-warn">{item.severity}</span> {item.message}
          </li>)}
        </ul>}

      <h3>Visitor statistics</h3>
      <p className="page-note">
        {data.visitor_statistics.available
          ? 'Visitor statistics are available.'
          : `Unavailable: ${data.visitor_statistics.reason ?? 'no reliable analytics source is configured.'}`}
      </p>
    </>}
  </section>;
}
