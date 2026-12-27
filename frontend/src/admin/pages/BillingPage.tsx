import { useCallback, useEffect, useRef, useState } from 'react';
import { useAdminAuth } from '../AdminContext';
import { adminApi } from '../client';
import { ConfirmDialog, type ConfirmRequest } from '../ConfirmDialog';
import type {
  AdminReferral, BillingCommission, BillingPayment, Withdrawal,
} from '../types';

const money = (cents: number) => `$${(cents / 100).toFixed(2)}`;
const when = (value: string | null) => value ? new Date(value).toLocaleString() : '—';

export function BillingPage() {
  const auth = useAdminAuth();
  const [payments, setPayments] = useState<BillingPayment[]>([]);
  const [commissions, setCommissions] = useState<BillingCommission[]>([]);
  const [referrals, setReferrals] = useState<AdminReferral[]>([]);
  const [withdrawals, setWithdrawals] = useState<Withdrawal[]>([]);
  const [withdrawalStatus, setWithdrawalStatus] = useState('all');
  const [references, setReferences] = useState<Record<string, string>>({});
  const [revealedAddresses, setRevealedAddresses] = useState<Record<string, string>>({});
  const revealTimers = useRef<Record<string, number>>({});
  const mounted = useRef(true);
  const [reasons, setReasons] = useState<Record<string, string>>({});
  const [refundAmounts, setRefundAmounts] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [pending, setPending] = useState<ConfirmRequest | null>(null);
  const [busy, setBusy] = useState(false);
  const working = useRef(false);
  const [refresh, setRefresh] = useState(0);
  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      Object.values(revealTimers.current).forEach((timer) => window.clearTimeout(timer));
      revealTimers.current = {};
    };
  }, []);

  useEffect(() => {
    let active = true;
    setLoading(true); setError(null);
    Promise.allSettled([
      adminApi.billingPayments(), adminApi.billingCommissions(),
      adminApi.billingReferrals(),
      adminApi.billingWithdrawals(withdrawalStatus === 'all' ? undefined : withdrawalStatus),
    ]).then(([paymentsResult, commissionsResult, referralsResult, withdrawalsResult]) => {
      if (!active) return;
      if (paymentsResult.status === 'fulfilled') setPayments(paymentsResult.value);
      if (commissionsResult.status === 'fulfilled') setCommissions(commissionsResult.value);
      if (referralsResult.status === 'fulfilled') setReferrals(referralsResult.value);
      if (withdrawalsResult.status === 'fulfilled') setWithdrawals(withdrawalsResult.value);
      const failed = [paymentsResult, commissionsResult, referralsResult, withdrawalsResult]
        .find((result) => result.status === 'rejected');
      if (failed && failed.status === 'rejected') {
        setError(failed.reason instanceof Error ? failed.reason.message : 'Some billing data could not be loaded.');
      }
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh, withdrawalStatus]);

  function reasonFor(id: string): string {
    return (reasons[id] ?? '').trim();
  }

  async function confirmPending() {
    if (!pending || working.current) return;
    working.current = true;
    setBusy(true);
    const request = pending;
    try {
      await request.run();
    } finally {
      working.current = false;
      setBusy(false);
      setPending(null);
    }
  }

  function ask(request: ConfirmRequest) {
    setError(null);
    setPending(request);
  }

  function decideReferral(referral: AdminReferral, decision: 'confirm' | 'reject') {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const label = decision === 'confirm' ? 'Confirm referral' : 'Reject referral';
    ask({
      title: `${label}?`, confirmLabel: decision === 'confirm' ? 'Confirm referral' : 'Confirm rejection',
      details: [
        { label: 'Referral', value: referral.referral_id },
        { label: 'Referrer user', value: referral.referrer_user_id },
        { label: 'Referred user', value: referral.referred_user_id },
        { label: 'Decision', value: decision === 'confirm'
          ? 'Confirm attribution (future commissions follow the confirmed referral)'
          : 'Reject attribution' },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.decideReferral(referral.referral_id, decision, undefined, auth.csrfToken!);
          setNotice(`Referral ${updated.referral_id.slice(0, 8)} is ${updated.status}.`);
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The referral could not be updated.');
        }
      },
    });
  }

  function decideCommission(commission: BillingCommission, decision: 'approve' | 'reject') {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reason = reasonFor(commission.commission_id) || undefined;
    const label = decision === 'approve' ? 'Approve commission' : 'Reject commission';
    ask({
      title: `${label}?`, confirmLabel: decision === 'approve' ? 'Confirm approval' : 'Confirm rejection',
      details: [
        { label: 'Commission', value: commission.commission_id },
        { label: 'Referrer user', value: commission.referrer_user_id },
        { label: 'Amount', value: money(commission.amount_usd_cents) },
        { label: 'Decision', value: decision },
        { label: 'Reason', value: reason ?? '—' },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.decideCommission(
            commission.commission_id, decision, reason, auth.csrfToken!);
          setNotice(`Commission ${updated.commission_id.slice(0, 8)} is ${updated.status}.`);
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The commission could not be updated.');
        }
      },
    });
  }

  function reverseCommission(commission: BillingCommission) {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reason = reasonFor(commission.commission_id);
    if (reason.length < 3) { setError('Enter a reversal reason (at least 3 characters).'); return; }
    ask({
      title: 'Reverse this commission?', confirmLabel: 'Confirm reversal',
      details: [
        { label: 'Commission', value: commission.commission_id },
        { label: 'Referrer user', value: commission.referrer_user_id },
        { label: 'Amount', value: money(commission.amount_usd_cents) },
        { label: 'Reason', value: reason },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.reverseCommission(commission.commission_id, reason, auth.csrfToken!);
          setNotice(`Commission ${updated.commission_id.slice(0, 8)} is ${updated.status}.`);
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The commission could not be reversed.');
        }
      },
    });
  }

  function refundPayment(payment: BillingPayment) {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reason = reasonFor(payment.payment_id);
    if (reason.length < 3) { setError('Enter a refund reason (at least 3 characters).'); return; }
    const rawAmount = (refundAmounts[payment.payment_id] ?? '').trim();
    let amountUsdCents: number | undefined;
    if (rawAmount) {
      const parsed = Number(rawAmount);
      const cents = Math.round(parsed * 100);
      if (!Number.isFinite(parsed) || !Number.isInteger(cents) || cents <= 0) {
        setError('Enter a positive partial refund amount in USD.'); return;
      }
      if (cents > payment.amount_usd_cents) {
        setError('The partial refund cannot exceed the payment amount.'); return;
      }
      amountUsdCents = cents;
    }
    ask({
      title: 'Refund this payment?', confirmLabel: 'Confirm refund',
      details: [
        { label: 'Payment', value: payment.payment_id },
        { label: 'User', value: payment.user_id },
        { label: 'Payment amount', value: money(payment.amount_usd_cents) },
        { label: 'Refund amount', value: amountUsdCents === undefined
          ? `Full refund (${money(payment.amount_usd_cents)})` : `${money(amountUsdCents)} partial` },
        { label: 'Reason', value: reason },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.refundPayment(payment.payment_id, reason, auth.csrfToken!, amountUsdCents);
          setNotice(`Payment ${updated.payment_id.slice(0, 8)} was refunded`
            + `${amountUsdCents === undefined ? '.' : ` (${money(amountUsdCents)} partial).`}`);
          setRefundAmounts((current) => ({ ...current, [payment.payment_id]: '' }));
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The payment could not be refunded.');
        }
      },
    });
  }

  function decide(withdrawal: Withdrawal, decision: 'approve' | 'reject') {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reason = reasonFor(withdrawal.withdrawal_id);
    if (reason.length < 3) { setError('Enter a decision reason (at least 3 characters).'); return; }
    const label = decision === 'approve' ? 'Approve withdrawal' : 'Reject withdrawal';
    ask({
      title: `${label}?`, confirmLabel: decision === 'approve' ? 'Confirm approval' : 'Confirm rejection',
      details: [
        { label: 'Withdrawal', value: withdrawal.withdrawal_id },
        { label: 'User', value: withdrawal.username ?? withdrawal.user_id },
        { label: 'Amount', value: `${money(withdrawal.amount_usd_cents)} ${withdrawal.currency}` },
        { label: 'Decision', value: decision },
        { label: 'Reason', value: reason },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.decideWithdrawal(
            withdrawal.withdrawal_id, decision, reason, auth.csrfToken!);
          setNotice(`Withdrawal ${updated.withdrawal_id.slice(0, 8)} is ${updated.status}.`);
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The withdrawal could not be updated.');
        }
      },
    });
  }

  function clearRevealTimer(withdrawalId: string) {
    const timer = revealTimers.current[withdrawalId];
    if (timer !== undefined) {
      window.clearTimeout(timer);
      delete revealTimers.current[withdrawalId];
    }
  }

  async function revealAddress(withdrawal: Withdrawal) {
    setError(null); setNotice(null);
    try {
      const result = await adminApi.revealWithdrawalAddress(withdrawal.withdrawal_id);
      if (!mounted.current) return;
      clearRevealTimer(withdrawal.withdrawal_id);
      setRevealedAddresses((current) => ({
        ...current, [withdrawal.withdrawal_id]: result.address,
      }));
      revealTimers.current[withdrawal.withdrawal_id] = window.setTimeout(() => {
        delete revealTimers.current[withdrawal.withdrawal_id];
        if (!mounted.current) return;
        setRevealedAddresses((current) => {
          if (!(withdrawal.withdrawal_id in current)) return current;
          const next = { ...current };
          delete next[withdrawal.withdrawal_id];
          return next;
        });
      }, 60_000);
    } catch (reason) {
      if (!mounted.current) return;
      setError(reason instanceof Error ? reason.message : 'The payout address could not be revealed.');
    }
  }

  function hideAddress(withdrawal: Withdrawal) {
    clearRevealTimer(withdrawal.withdrawal_id);
    setRevealedAddresses((current) => {
      const next = { ...current };
      delete next[withdrawal.withdrawal_id];
      return next;
    });
  }

  function hideAllAddresses() {
    Object.values(revealTimers.current).forEach((timer) => window.clearTimeout(timer));
    revealTimers.current = {};
    setRevealedAddresses({});
  }

  async function copyAddress(withdrawal: Withdrawal) {
    const revealed = revealedAddresses[withdrawal.withdrawal_id];
    if (!revealed) return;
    try {
      await navigator.clipboard.writeText(revealed);
      setNotice(`Payout address copied for ${withdrawal.withdrawal_id.slice(0, 8)}.`);
    } catch {
      setError('The payout address could not be copied.');
    }
  }

  function pay(withdrawal: Withdrawal) {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const reference = (references[withdrawal.withdrawal_id] ?? '').trim();
    if (reference.length < 3) { setError('Enter the payout reference (at least 3 characters).'); return; }
    ask({
      title: 'Record this payout as paid?', confirmLabel: 'Confirm payout',
      details: [
        { label: 'Withdrawal', value: withdrawal.withdrawal_id },
        { label: 'User', value: withdrawal.username ?? withdrawal.user_id },
        { label: 'Amount', value: `${money(withdrawal.amount_usd_cents)} ${withdrawal.currency}` },
        { label: 'Payout reference', value: reference },
      ],
      run: async () => {
        setError(null); setNotice(null);
        try {
          const updated = await adminApi.payWithdrawal(
            withdrawal.withdrawal_id, reference, undefined, auth.csrfToken!);
          setNotice(`Payout recorded for ${updated.withdrawal_id.slice(0, 8)}: ${updated.payout_reference}.`);
          setReferences((current) => ({ ...current, [withdrawal.withdrawal_id]: '' }));
          reload();
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : 'The payout could not be recorded.');
        }
      },
    });
  }

  return <section className="panel" aria-labelledby="admin-billing-title">
    <div className="panel-header">
      <h2 id="admin-billing-title">Billing, payments and payouts</h2>
      <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button>
    </div>
    {error && <p className="filter-validation" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}
    {loading ? <p className="page-note" role="status">Loading billing administration…</p> : <>
      <h3>Payments</h3>
      {payments.length === 0 ? <p className="page-note">No payments yet.</p>
        : <div className="table-scroll"><table className="admin-table">
          <thead><tr>
            <th scope="col">Created</th><th scope="col">User</th><th scope="col">Amount</th>
            <th scope="col">Status</th><th scope="col">Verified</th><th scope="col">Refund</th>
          </tr></thead>
          <tbody>{payments.map((item) => <tr key={item.payment_id}>
            <td>{when(item.created_at)}</td>
            <td>{item.user_id.slice(0, 8)}</td>
            <td>{money(item.amount_usd_cents)}</td>
            <td><span className={`tag ${item.status === 'verified' ? 'tone-good'
              : item.status === 'failed' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            <td>{when(item.verified_at)}</td>
            <td>{item.refunded_at ? <span>Refunded {when(item.refunded_at)}</span>
              : item.status === 'verified' ? <div>
                <input aria-label="Refund reason" maxLength={500} placeholder="Reason"
                  value={reasons[item.payment_id] ?? ''}
                  onChange={(event) => setReasons((current) => ({ ...current, [item.payment_id]: event.target.value }))} />
                <input aria-label="Partial refund amount (USD)" inputMode="decimal"
                  placeholder="Optional (blank = full)"
                  value={refundAmounts[item.payment_id] ?? ''}
                  onChange={(event) => setRefundAmounts((current) => ({ ...current, [item.payment_id]: event.target.value }))} />
                <button className="button button-subtle" onClick={() => void refundPayment(item)}>Refund</button>
              </div> : <span>—</span>}</td>
          </tr>)}</tbody>
        </table></div>}

      <h3>Referral review</h3>
      {referrals.length === 0 ? <p className="page-note">No referrals yet.</p>
        : <div className="table-scroll"><table className="admin-table">
          <thead><tr>
            <th scope="col">Created</th><th scope="col">Referrer</th><th scope="col">Referred user</th>
            <th scope="col">Flags</th><th scope="col">Status</th><th scope="col">Review</th>
          </tr></thead>
          <tbody>{referrals.map((item) => <tr key={item.referral_id}>
            <td>{when(item.created_at)}</td>
            <td>{item.referrer_user_id.slice(0, 8)}</td>
            <td>{item.referred_user_id.slice(0, 8)}</td>
            <td><code>{item.risk_flags}</code></td>
            <td><span className={`tag ${item.status === 'confirmed' ? 'tone-good'
              : item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            <td>{item.status === 'pending' ? <div className="heading-actions">
              <button className="button button-subtle" onClick={() => void decideReferral(item, 'confirm')}>Confirm referral</button>
              <button className="button button-subtle" onClick={() => void decideReferral(item, 'reject')}>Reject referral</button>
            </div> : <span>{item.reviewed_by ?? '—'}</span>}</td>
          </tr>)}</tbody>
        </table></div>}

      <h3>Commission ledger</h3>
      {commissions.length === 0
        ? <p className="page-note">No commissions yet. A commission is credited only after a verified webhook.</p>
        : <div className="table-scroll"><table className="admin-table">
          <thead><tr>
            <th scope="col">Earned</th><th scope="col">Referrer</th><th scope="col">Referred user</th>
            <th scope="col">Amount</th><th scope="col">Status</th><th scope="col">Action</th>
          </tr></thead>
          <tbody>{commissions.map((item) => <tr key={item.commission_id}>
            <td>{when(item.earned_at)}</td>
            <td>{item.referrer_user_id.slice(0, 8)}</td>
            <td>{item.referred_user_id.slice(0, 8)}</td>
            <td>{money(item.amount_usd_cents)}</td>
            <td><span className={`tag ${item.status === 'paid' || item.status === 'approved' ? 'tone-good'
              : item.status === 'rejected' || item.status === 'reversed' ? 'tone-short' : 'tone-warn'}`}>
              {item.status}</span></td>
            <td>{(item.status === 'pending' || item.status === 'approved') && <div>
              <input aria-label="Commission reason" maxLength={500} placeholder="Reason (required to reverse)"
                value={reasons[item.commission_id] ?? ''}
                onChange={(event) => setReasons((current) => ({ ...current, [item.commission_id]: event.target.value }))} />
              {item.status === 'pending' && <div className="heading-actions">
                <button className="button button-subtle" onClick={() => void decideCommission(item, 'approve')}>Approve commission</button>
                <button className="button button-subtle" onClick={() => void decideCommission(item, 'reject')}>Reject commission</button>
              </div>}
              {item.status === 'approved' && <button className="button button-subtle"
                onClick={() => void reverseCommission(item)}>Reverse commission</button>}
            </div>}
              {item.status === 'rejected' && <span>{item.reversal_reason ?? '—'}</span>}
              {item.status === 'reversed' && <span>{item.reversal_reason ?? '—'}</span>}
              {item.status === 'paid' && <span>Paid out</span>}
            </td>
          </tr>)}</tbody>
        </table></div>}

      <div className="panel-header">
        <h3>Withdrawal requests</h3>
        <div className="admin-filters">
          <label htmlFor="withdrawal-status-filter">Status filter
            <select id="withdrawal-status-filter" value={withdrawalStatus}
              onChange={(event) => { hideAllAddresses(); setWithdrawalStatus(event.target.value); }}>
              <option value="all">All states</option>
              <option value="requested">Requested (pending)</option>
              <option value="approved">Approved</option>
              <option value="paid">Paid</option>
              <option value="rejected">Rejected</option>
            </select>
          </label>
        </div>
      </div>
      {withdrawals.length === 0
        ? <p className="page-note">No withdrawal requests. Users request a payout from their available commission balance.</p>
        : <div className="table-scroll"><table className="admin-table withdrawal-table">
          <thead><tr>
            <th scope="col">Requested</th><th scope="col">User</th><th scope="col">Amount</th>
            <th scope="col">Available balance</th><th scope="col">Referral earnings</th>
            <th scope="col">Payment details</th><th scope="col">Status</th><th scope="col">Payout</th>
          </tr></thead>
          <tbody>{withdrawals.map((item) => <tr key={item.withdrawal_id}>
            <td data-label="Requested">{when(item.requested_at)}</td>
            <td data-label="User">{item.username ?? item.user_id.slice(0, 8)}
              {item.email && <div className="page-note">{item.email}</div>}</td>
            <td data-label="Amount">{money(item.amount_usd_cents)} {item.currency}</td>
            <td data-label="Available balance">{money(item.available_usd_cents ?? 0)}</td>
            <td data-label="Referral earnings">{money(item.earned_usd_cents ?? 0)}</td>
            <td data-label="Payment details"><code>{item.address}</code>
              {revealedAddresses[item.withdrawal_id]
                ? <div>
                  <code>{revealedAddresses[item.withdrawal_id]}</code>
                  <div className="heading-actions">
                    <button className="button button-subtle"
                      onClick={() => void copyAddress(item)}>Copy payout address</button>
                    <button className="button button-subtle"
                      onClick={() => hideAddress(item)}>Hide payout address</button>
                  </div>
                </div>
                : <button className="button button-subtle"
                  onClick={() => void revealAddress(item)}>Reveal payout address</button>}
              <div className="page-note">{item.currency}</div></td>
            <td data-label="Status"><span className={`tag ${item.status === 'paid' ? 'tone-good'
              : item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            <td data-label="Payout">{item.status === 'requested' && <div>
              <label htmlFor={`reason-${item.withdrawal_id}`}>Withdrawal reason</label>
              <input id={`reason-${item.withdrawal_id}`} maxLength={500}
                value={reasons[item.withdrawal_id] ?? ''}
                onChange={(event) => setReasons((current) => ({
                  ...current, [item.withdrawal_id]: event.target.value,
                }))} />
              <div className="heading-actions">
                <button className="button button-subtle" onClick={() => void decide(item, 'approve')}>Approve</button>
                <button className="button button-subtle" onClick={() => void decide(item, 'reject')}>Reject</button>
              </div>
            </div>}
              {item.status === 'approved' && <div>
                <label htmlFor={`payout-${item.withdrawal_id}`}>Payout reference</label>
                <input id={`payout-${item.withdrawal_id}`} maxLength={200}
                  value={references[item.withdrawal_id] ?? ''}
                  onChange={(event) => setReferences((current) => ({
                    ...current, [item.withdrawal_id]: event.target.value,
                  }))} />
                <button className="button" onClick={() => void pay(item)}>Record payout</button>
              </div>}
              {item.status === 'paid' && <span>{item.payout_reference}</span>}
              {item.status === 'rejected' && <span>{item.note ?? '—'}</span>}
            </td>
          </tr>)}</tbody>
        </table></div>}
    </>}
    <ConfirmDialog request={pending} busy={busy}
      onCancel={() => { if (!busy) setPending(null); }}
      onConfirm={() => void confirmPending()} />
  </section>;
}
