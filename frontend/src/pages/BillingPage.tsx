import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import type { BillingCheckout, BillingPayment, BillingPlans, BillingStatus, ReferralSummary, WithdrawalList } from '../api/contracts';
import { useAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const money = (cents: number | null | undefined) =>
  cents === null || cents === undefined ? '—' : `$${(cents / 100).toFixed(2)}`;
const when = (value: string | null) => value ? new Date(value).toLocaleString() : '—';

function reasonText(status: BillingStatus) {
  const entitlement = status.entitlement;
  if (entitlement.reason === 'admin') return 'Administrator access';
  if (entitlement.reason === 'staff_account') return 'Workspace staff account';
  if (entitlement.reason === 'subscription') return `Subscription active until ${when(entitlement.subscription_ends_at)}`;
  if (entitlement.reason === 'trial') return `Trial active until ${when(entitlement.trial_ends_at)}`;
  if (entitlement.reason === 'email_verification_required') return 'Verify your email address to activate the 30-day trial';
  return 'Free access — premium features are locked';
}

export function BillingPage() {
  const auth = useAuth();
  const guest = !auth.user;
  const [plans, setPlans] = useState<BillingPlans | null>(null);
  const [plansError, setPlansError] = useState<string | null>(null);
  const [status, setStatus] = useState<BillingStatus | null>(null);
  const [referrals, setReferrals] = useState<ReferralSummary | null>(null);
  const [withdrawals, setWithdrawals] = useState<WithdrawalList | null>(null);
  const [payments, setPayments] = useState<BillingPayment[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [checkout, setCheckout] = useState<BillingCheckout | null>(null);
  const [amount, setAmount] = useState('');
  const [currency, setCurrency] = useState('USDT');
  const [address, setAddress] = useState('');
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    if (guest) {
      setLoading(false);
      api.billingPlans()
        .then((value) => { if (active) setPlans(value); })
        .catch((reason: unknown) => { if (active) setPlansError(reason instanceof Error ? reason.message : 'Pricing could not be loaded.'); });
      return () => { active = false; };
    }
    setLoading(true); setError(null);
    Promise.all([api.billingStatus(), api.billingReferrals(), api.billingWithdrawals(), api.billingPayments()])
      .then(([nextStatus, nextReferrals, nextWithdrawals, nextPayments]) => {
        if (!active) return;
        setStatus(nextStatus); setReferrals(nextReferrals); setWithdrawals(nextWithdrawals); setPayments(nextPayments);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Billing data could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [guest, refresh]);

  async function startCheckout() {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    setBusy(true); setError(null); setNotice(null);
    try {
      const created = await api.billingCheckout(auth.csrfToken);
      setCheckout(created);
      setNotice('Sandbox invoice created. Confirm it below. No real payment is taken.');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The sandbox invoice could not be created.');
    } finally { setBusy(false); }
  }

  async function confirmSandbox() {
    if (!checkout || !auth.csrfToken) return;
    setBusy(true); setError(null);
    try {
      const result = await api.billingSandboxConfirm(checkout.payment.payment_id, auth.csrfToken);
      setNotice(`Sandbox webhook outcome: ${result.outcome}.`);
      if (result.outcome === 'verified' || result.outcome === 'already_verified') {
        setCheckout(null);
        reload();
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The sandbox payment was not confirmed.');
    } finally { setBusy(false); }
  }

  async function resendVerification() {
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    setBusy(true); setError(null); setNotice(null);
    try {
      const result = await api.billingResendVerification(auth.csrfToken);
      setNotice(result.delivery === 'already_verified'
        ? 'This email address is already verified.'
        : `Verification email queued for ${result.email ?? 'your address'} (${result.delivery}). Check your inbox.`);
      reload();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The verification email could not be sent.');
    } finally { setBusy(false); }
  }

  async function requestWithdrawal(event: FormEvent) {
    event.preventDefault();
    if (!auth.csrfToken) { setError('Your session expired. Sign in again.'); return; }
    const cents = Math.round(Number(amount) * 100);
    if (!Number.isInteger(cents) || cents <= 0) { setError('Enter a positive withdrawal amount.'); return; }
    setBusy(true); setError(null); setNotice(null);
    try {
      await api.billingRequestWithdrawal({ amount_usd_cents: cents, currency, address: address.trim() }, auth.csrfToken);
      setAmount(''); setAddress('');
      setNotice('Withdrawal requested. An administrator must approve it and record the payout.');
      reload();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The withdrawal could not be requested.');
    } finally { setBusy(false); }
  }

  if (guest) return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">BILLING</span><h1>Plan, referrals and payouts</h1>
        <p>Premium access is checked on the server. Payments use the sandbox provider only.</p></div>
      <div className="heading-actions"><Link className="button" to="/pricing">See plans</Link></div>
    </div>
    {plansError && <ErrorState detail={plansError} />}
    {!plans && !plansError && <LoadingState label="Loading plans" />}
    {plans && <div className="dashboard-grid">
      <section className="panel"><div className="panel-header"><h2>Premium plan</h2><span className="count-chip">${(plans.plan.price_usd_cents / 100).toFixed(2)} / month</span></div>
        <p className="page-note">{plans.plan.trial_days}-day trial after email verification, then ${(plans.plan.price_usd_cents / 100).toFixed(2)} per {plans.plan.subscription_days} days.</p>
        <p className="page-note">Referral commission: {plans.plan.commission_rate_bps / 100}% of verified paid revenue.</p></section>
      <section className="panel"><div className="panel-header"><h2>Account billing tools</h2><span className="tag tone-warn">SIGN IN REQUIRED</span></div>
        <p className="page-note">Sign in to see your plan state, referral code, commission balance and withdrawal history.</p></section>
    </div>}
    <GuestLock title="Sign in or create an account to manage your billing."
      detail="Trial state, subscription status, email verification, referral commissions and withdrawal options are available to signed-in accounts. Plans and public market data stay open." />
  </section>;

  if (loading && !status) return <section className="page-content"><LoadingState label="Loading billing" /></section>;
  if (error && !status) return <section className="page-content"><ErrorState detail={error} onRetry={reload} /></section>;
  if (!status || !referrals || !withdrawals) return <section className="page-content"><LoadingState label="Loading billing" /></section>;

  const referralLink = status.entitlement.referral_code
    ? `${window.location.origin}/register?ref=${status.entitlement.referral_code}` : null;

  return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">BILLING</span><h1>Plan, referrals and payouts</h1>
        <p>Premium access is checked on the server. Payments use the sandbox provider only.</p></div>
      <div className="heading-actions"><button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button></div>
    </div>

    {error && <p className="filter-validation" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}

    <div className="dashboard-grid">
      <section className="panel" aria-labelledby="plan-title">
        <div className="panel-header"><h2 id="plan-title">Your plan</h2>
          <span className={`tag ${status.entitlement.premium ? 'tone-good' : 'tone-warn'}`}>
            {status.entitlement.premium ? 'PREMIUM' : 'FREE'}</span></div>
        <p className="page-note">{reasonText(status)}</p>
        <p className="page-note">Plan price: {money(status.plan.price_usd_cents)} for {status.plan.subscription_days} days.
          Trial: {status.plan.trial_days} days. Referral commission: {status.plan.commission_rate_bps / 100}%.</p>
        {status.subscription && <p className="page-note">Period started {when(status.subscription.current_period_start)},
          ends {when(status.subscription.current_period_end)}.</p>}
        {status.email && status.entitlement.account_kind === 'self' && <div className="page-note">
          <p>Email: <strong>{status.email.email ?? '—'}</strong>{' '}
            <span className={`tag ${status.email.verified ? 'tone-good' : 'tone-warn'}`}>
              {status.email.verified ? 'VERIFIED' : 'NOT VERIFIED'}</span></p>
          {!status.email.verified && <p>Open the verification link sent to this address to start the trial.
            {status.email.pending_until ? ` The current link expires ${when(status.email.pending_until)}.` : ''}</p>}
          {!status.email.verified && <button className="button button-subtle" onClick={() => void resendVerification()} disabled={busy}>
            Resend verification email
          </button>}
        </div>}
        {!status.entitlement.premium && <p className="page-note">Premium pages are locked until you pay. Public market data stays open.</p>}
        {status.entitlement.reason !== 'admin' && status.entitlement.reason !== 'staff_account' &&
          <div className="heading-actions">
            <button className="button" onClick={() => void startCheckout()} disabled={busy}>
              {busy ? 'Creating invoice…' : 'Upgrade to Premium / Subscribe'}
            </button>
            <Link className="button button-subtle" to="/pricing">Compare plans</Link>
          </div>}
        {checkout && <div className="panel" style={{ marginTop: 12 }}>
          <p className="page-note">Payment reference <code>{checkout.payment.payment_id}</code> · invoice <code>{checkout.invoice_id}</code>
            for {money(checkout.amount_usd_cents)} via {checkout.provider} ({checkout.sandbox ? 'sandbox' : 'live'}).</p>
          <p className="page-note">{checkout.note}</p>
          <button className="button" onClick={() => void confirmSandbox()} disabled={busy}>Confirm sandbox payment</button>
        </div>}
      </section>

      <section className="panel" aria-labelledby="referral-title">
        <div className="panel-header"><h2 id="referral-title">Referrals</h2>
          <span className="panel-meta">{referrals.referrals.length} invited</span></div>
        {referralLink ? <>
          <p className="page-note">Your code: <strong>{referrals.referral_code}</strong></p>
          <p className="page-note">Share link: <code>{referralLink}</code></p>
          <div className="heading-actions">
            <button className="button button-subtle" type="button"
              onClick={() => navigator.clipboard?.writeText(referrals.referral_code ?? '')}>Copy code</button>
            <button className="button button-subtle" type="button"
              onClick={() => navigator.clipboard?.writeText(referralLink)}>Copy link</button>
          </div>
        </> : <p className="page-note">No referral code is available for this account.</p>}
        <p className="page-note">Earned {money(referrals.commission_balance.earned_usd_cents)} ·
          available {money(referrals.commission_balance.available_usd_cents)} ·
          paid {money(referrals.commission_balance.paid_usd_cents)}</p>
        {referrals.referrals.length === 0 ? <EmptyState title="No referrals yet" detail="Share your code to invite a new account." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">Account</th><th scope="col">Joined</th><th scope="col">Commission</th></tr></thead>
            <tbody>{referrals.referrals.map((item) => <tr key={item.referral_id}>
              <td>{item.referred_username ?? item.referred_user_id}</td>
              <td>{when(item.created_at)}</td>
              <td>{money(item.earned_usd_cents)}</td>
            </tr>)}</tbody>
          </table></div>}
      </section>

      <section className="panel" aria-labelledby="ledger-title">
        <div className="panel-header"><h2 id="ledger-title">Commission ledger</h2></div>
        {referrals.commissions.length === 0 ? <EmptyState title="No commissions yet" detail="A 10% commission is recorded only after a signed payment webhook verifies a referred user's payment." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">Earned</th><th scope="col">Amount</th><th scope="col">Rate</th><th scope="col">Status</th></tr></thead>
            <tbody>{referrals.commissions.map((item) => <tr key={item.commission_id}>
              <td>{when(item.earned_at)}</td>
              <td>{money(item.amount_usd_cents)}</td>
              <td>{item.rate_bps / 100}%</td>
              <td><span className={`tag ${item.status === 'paid' || item.status === 'approved' ? 'tone-good' : item.status === 'rejected' || item.status === 'reversed' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
            </tr>)}</tbody>
          </table></div>}
      </section>

      <section className="panel" aria-labelledby="withdraw-title">
        <div className="panel-header"><h2 id="withdraw-title">Withdrawals</h2>
          <span className="panel-meta">Available {money(withdrawals.commission_balance.available_usd_cents)}</span></div>
        <form className="withdrawal-form" onSubmit={(event) => void requestWithdrawal(event)}>
          <div className="withdrawal-field">
            <label htmlFor="withdraw-amount">Amount (USD)</label>
            <input id="withdraw-amount" inputMode="decimal" value={amount}
              onChange={(event) => setAmount(event.target.value)} placeholder="10.00" />
          </div>
          <div className="withdrawal-field">
            <label htmlFor="withdraw-currency">Currency</label>
            <select id="withdraw-currency" value={currency} onChange={(event) => setCurrency(event.target.value)}>
              <option value="USDT">USDT</option><option value="USDC">USDC</option><option value="USD">USD</option>
            </select>
          </div>
          <div className="withdrawal-field">
            <label htmlFor="withdraw-address">Payout address</label>
            <input id="withdraw-address" required minLength={10} maxLength={200} value={address}
              onChange={(event) => setAddress(event.target.value)} />
          </div>
          <p className="page-note">An administrator reviews each request and records the payout reference.</p>
          <button className="button" type="submit" disabled={busy || withdrawals.commission_balance.available_usd_cents <= 0}>
            Request withdrawal
          </button>
        </form>
        {withdrawals.items.length > 0 && <div className="table-scroll" style={{ marginTop: 12 }}>
          <table className="admin-table">
            <thead><tr><th scope="col">Requested</th><th scope="col">Amount</th><th scope="col">Status</th><th scope="col">Payout reference</th></tr></thead>
            <tbody>{withdrawals.items.map((item) => <tr key={item.withdrawal_id}>
              <td>{when(item.requested_at)}</td>
              <td>{money(item.amount_usd_cents)} {item.currency}</td>
              <td><span className={`tag ${item.status === 'paid' ? 'tone-good' : item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
              <td>{item.payout_reference ?? '—'}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </section>
      <section className="panel" aria-labelledby="payments-title">
        <div className="panel-header"><h2 id="payments-title">Payment history</h2>
          <span className="panel-meta">{payments.length} payments</span></div>
        {payments.length === 0 ? <EmptyState title="No payments yet" detail="Sandbox payments appear here after checkout." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">Reference</th><th scope="col">Created</th><th scope="col">Amount</th><th scope="col">Status</th><th scope="col">Verified</th></tr></thead>
            <tbody>{payments.map((item) => <tr key={item.payment_id}>
              <td><code>{item.payment_id}</code></td>
              <td>{when(item.created_at)}</td>
              <td>{money(item.amount_usd_cents)} {item.currency}</td>
              <td><span className={`tag ${item.status === 'confirmed' ? 'tone-good' : item.status === 'failed' || item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
              <td>{when(item.verified_at)}</td>
            </tr>)}</tbody>
          </table></div>}
      </section>
    </div>
    <p className="page-note">Provider: {status.provider.name} · mode {status.provider.mode}.
      {status.provider.configured ? '' : ' Webhook secret is not configured, so payment activation is disabled.'}</p>
  </section>;
}
