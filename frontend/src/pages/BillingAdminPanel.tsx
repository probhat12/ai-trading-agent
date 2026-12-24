import { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';
import type { BillingCommission, BillingPayment, Withdrawal } from '../api/contracts';
import { useAuth } from '../auth/AuthContext';
import { EmptyState, LoadingState } from '../components/States';

const money = (cents: number) => `$${(cents / 100).toFixed(2)}`;
const when = (value: string | null) => value ? new Date(value).toLocaleString() : '—';

export function BillingAdminPanel() {
  const auth = useAuth();
  const [payments, setPayments] = useState<BillingPayment[]>([]);
  const [commissions, setCommissions] = useState<BillingCommission[]>([]);
  const [withdrawals, setWithdrawals] = useState<Withdrawal[]>([]);
  const [references, setReferences] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setLoading(true); setError(null);
    Promise.all([api.billingAdminPayments(), api.billingAdminCommissions(), api.billingAdminWithdrawals()])
      .then(([nextPayments, nextCommissions, nextWithdrawals]) => {
        if (!active) return;
        setPayments(nextPayments); setCommissions(nextCommissions); setWithdrawals(nextWithdrawals);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Billing administration data could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh]);

  async function decide(withdrawal: Withdrawal, decision: 'approve' | 'reject') {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    setError(null); setNotice(null);
    try {
      const updated = await api.billingAdminDecideWithdrawal(withdrawal.withdrawal_id, decision, undefined, auth.csrfToken);
      setNotice(`Withdrawal ${updated.withdrawal_id.slice(0, 8)} is ${updated.status}.`);
      reload();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The withdrawal could not be updated.');
    }
  }

  async function pay(withdrawal: Withdrawal) {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reference = (references[withdrawal.withdrawal_id] ?? '').trim();
    if (reference.length < 3) { setError('Enter the payout reference (at least 3 characters).'); return; }
    setError(null); setNotice(null);
    try {
      const updated = await api.billingAdminPayWithdrawal(withdrawal.withdrawal_id, reference, undefined, auth.csrfToken);
      setNotice(`Payout recorded for ${updated.withdrawal_id.slice(0, 8)}: ${updated.payout_reference}.`);
      setReferences((current) => ({ ...current, [withdrawal.withdrawal_id]: '' }));
      reload();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The payout could not be recorded.');
    }
  }

  return <section className="panel" aria-labelledby="billing-admin-title">
    <div className="panel-header"><h2 id="billing-admin-title">Billing, payments and payouts</h2>
      <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button></div>
    {error && <p className="filter-validation" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}
    {loading ? <LoadingState label="Loading billing administration" /> : <>
      <h3>Payments</h3>
      {payments.length === 0 ? <p className="page-note">No payments yet.</p> :
        <div className="table-scroll"><table className="admin-table">
          <thead><tr><th scope="col">Created</th><th scope="col">User</th><th scope="col">Amount</th><th scope="col">Status</th><th scope="col">Verified</th></tr></thead>
          <tbody>{payments.map((item) => <tr key={item.payment_id}>
            <td>{when(item.created_at)}</td>
            <td>{item.user_id.slice(0, 8)}</td>
            <td>{money(item.amount_usd_cents)}</td>
            <td><span className={`tag ${item.status === 'verified' ? 'tone-good' : item.status === 'failed' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            <td>{when(item.verified_at)}</td>
          </tr>)}</tbody>
        </table></div>}

      <h3>Commission ledger</h3>
      {commissions.length === 0 ? <p className="page-note">No commissions yet. A commission is credited only after a verified webhook.</p> :
        <div className="table-scroll"><table className="admin-table">
          <thead><tr><th scope="col">Earned</th><th scope="col">Referrer</th><th scope="col">Referred user</th><th scope="col">Amount</th><th scope="col">Status</th></tr></thead>
          <tbody>{commissions.map((item) => <tr key={item.commission_id}>
            <td>{when(item.earned_at)}</td>
            <td>{item.referrer_user_id.slice(0, 8)}</td>
            <td>{item.referred_user_id.slice(0, 8)}</td>
            <td>{money(item.amount_usd_cents)}</td>
            <td><span className={`tag ${item.status === 'paid' ? 'tone-good' : 'tone-warn'}`}>{item.status}</span></td>
          </tr>)}</tbody>
        </table></div>}

      <h3>Withdrawal requests</h3>
      {withdrawals.length === 0 ? <EmptyState title="No withdrawal requests" detail="Users request a payout from their available commission balance." /> :
        <div className="table-scroll"><table className="admin-table">
          <thead><tr><th scope="col">Requested</th><th scope="col">User</th><th scope="col">Amount</th><th scope="col">Address</th><th scope="col">Status</th><th scope="col">Payout</th></tr></thead>
          <tbody>{withdrawals.map((item) => <tr key={item.withdrawal_id}>
            <td>{when(item.requested_at)}</td>
            <td>{item.user_id.slice(0, 8)}</td>
            <td>{money(item.amount_usd_cents)} {item.currency}</td>
            <td><code>{item.address.slice(0, 18)}…</code></td>
            <td><span className={`tag ${item.status === 'paid' ? 'tone-good' : item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            <td>
              {item.status === 'requested' && <div className="heading-actions">
                <button className="button button-subtle" onClick={() => void decide(item, 'approve')}>Approve</button>
                <button className="button button-subtle" onClick={() => void decide(item, 'reject')}>Reject</button>
              </div>}
              {item.status === 'approved' && <div>
                <label htmlFor={`payout-${item.withdrawal_id}`}>Payout reference</label>
                <input id={`payout-${item.withdrawal_id}`} maxLength={200}
                  value={references[item.withdrawal_id] ?? ''}
                  onChange={(event) => setReferences((current) => ({ ...current, [item.withdrawal_id]: event.target.value }))} />
                <button className="button" onClick={() => void pay(item)}>Record payout</button>
              </div>}
              {item.status === 'paid' && <span>{item.payout_reference}</span>}
              {item.status === 'rejected' && <span>—</span>}
            </td>
          </tr>)}</tbody>
        </table></div>}
    </>}
  </section>;
}
