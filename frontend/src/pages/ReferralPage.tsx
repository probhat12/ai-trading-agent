import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import type { BillingPlans, ReferralSummary, WithdrawalList } from '../api/contracts';
import { useAuth } from '../auth/AuthContext';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const money = (cents: number | null | undefined) =>
  cents === null || cents === undefined ? '—' : `$${(cents / 100).toFixed(2)}`;
const when = (value: string | null) => value ? new Date(value).toLocaleString() : '—';

function referralTone(status: string | undefined) {
  if (status === 'confirmed') return 'tone-good';
  if (status === 'rejected') return 'tone-short';
  return 'tone-warn';
}

function commissionTone(status: string) {
  if (status === 'paid' || status === 'approved') return 'tone-good';
  if (status === 'rejected' || status === 'reversed') return 'tone-short';
  return 'tone-warn';
}

export function ReferralPage() {
  const auth = useAuth();
  const signedIn = Boolean(auth.user);
  const [plans, setPlans] = useState<BillingPlans | null>(null);
  const [referrals, setReferrals] = useState<ReferralSummary | null>(null);
  const [withdrawals, setWithdrawals] = useState<WithdrawalList | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [amount, setAmount] = useState('');
  const [currency, setCurrency] = useState('USDT');
  const [address, setAddress] = useState('');
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    api.billingPlans()
      .then((value) => { if (active) setPlans(value); })
      .catch(() => { if (active) setPlans(null); });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    if (!signedIn) {
      setReferrals(null); setWithdrawals(null); setError(null); setLoading(false);
      return;
    }
    let active = true;
    setLoading(true); setError(null);
    Promise.all([api.billingReferrals(), api.billingWithdrawals()])
      .then(([nextReferrals, nextWithdrawals]) => {
        if (!active) return;
        setReferrals(nextReferrals); setWithdrawals(nextWithdrawals);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Referral data could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [signedIn, refresh]);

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

  function copyCode(code: string) {
    if (!navigator.clipboard) { setNotice('Copy the referral code from the box above.'); return; }
    void navigator.clipboard.writeText(code)
      .then(() => setNotice('Referral code copied.'))
      .catch(() => setNotice('Copy the referral code from the box above.'));
  }

  function copyLink(link: string) {
    if (!navigator.clipboard) { setNotice('Copy the referral link from the box above.'); return; }
    void navigator.clipboard.writeText(link)
      .then(() => setNotice('Referral link copied.'))
      .catch(() => setNotice('Copy the referral link from the box above.'));
  }

  function shareReferral(code: string, link: string) {
    if (navigator.share) {
      void navigator.share({ title: 'BANKRUPT AI referral', text: `Use referral code ${code}`, url: link })
        .then(() => setNotice('Referral shared.'))
        .catch(() => setNotice('Copy the referral link from the box above.'));
      return;
    }
    copyLink(link);
  }

  const rate = (plans?.plan.commission_rate_bps ?? 1000) / 100;
  const referralLink = referrals?.referral_code
    ? `${window.location.origin}/register?ref=${referrals.referral_code}` : null;

  return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">REFERRAL PROGRAM</span><h1>Referral program</h1>
        <p>Invite new users and earn a share of verified subscription revenue.
          Personal referral tools open after sign in.</p></div>
      <div className="heading-actions">
        {signedIn ? <button className="button button-subtle" onClick={reload} disabled={loading}>Refresh</button> :
          <><Link className="button" to="/register">Create account</Link>
            <Link className="button button-subtle" to="/login">Sign in</Link></>}
      </div>
    </div>

    <div className="dashboard-grid">
      <section className="panel" aria-labelledby="referral-how-title">
        <div className="panel-header"><h2 id="referral-how-title">How referrals work</h2>
          <span className="tag tone-good">{rate}% commission</span></div>
        <ol className="public-list">
          <li><span>Share your personal referral code or link with a new user.</span><span>Step 1</span></li>
          <li><span>The new user enters the code during registration. The code is optional and becomes permanent after confirmation.</span><span>Step 2</span></li>
          <li><span>After the invited user pays and the signed payment webhook verifies the payment, the commission is recorded once.</span><span>Step 3</span></li>
          <li><span>Approved commission becomes available. Pending commission waits for administrator review.</span><span>Step 4</span></li>
        </ol>
        <p className="page-note">A referral does not change the price for the invited user.
          Referral attribution is stored on the server and cannot be changed after confirmation.</p>
      </section>

      <section className="panel" aria-labelledby="referral-rules-title">
        <div className="panel-header"><h2 id="referral-rules-title">Eligibility and payout rules</h2></div>
        <ul className="public-list referral-rules">
          <li><span>Eligibility</span><span>Any self-registered account with a verified email can share a referral code.</span></li>
          <li><span>Attribution</span><span>A valid, existing code must be entered at registration. Self-referral is blocked, and each new account has at most one referrer.</span></li>
          <li><span>Review</span><span>Shared IP addresses, duplicate prevention and high referral velocity flag referrals for administrator review.</span></li>
          <li><span>Commission</span><span>{rate}% of each verified paid amount, recorded after a signed webhook confirms the payment.</span></li>
          <li><span>Payouts</span><span>Request a USDT, USDC or USD withdrawal from approved commission. An administrator approves each request and records the payout reference.</span></li>
          <li><span>Refunds</span><span>Unpaid commission that matches a refunded payment is reversed. Commission already paid out is not taken back.</span></li>
        </ul>
      </section>
    </div>

    {!signedIn && <section className="panel" style={{ marginTop: 14 }} aria-labelledby="referral-locked-title">
      <div className="panel-header"><h2 id="referral-locked-title">Personal referral tools</h2>
        <span className="tag tone-warn">SIGN IN REQUIRED</span></div>
      <p className="page-note">Sign in or create an account to get your referral code and link,
        see invited users and attribution status, review commission history, check balances and request withdrawals.
        Personal referral data is visible only to the signed-in account.</p>
      <div className="heading-actions">
        <Link className="button" to="/register">Create account</Link>
        <Link className="button button-subtle" to="/login">Sign in</Link>
      </div>
    </section>}

    {signedIn && <>
      {error && <p className="filter-validation" role="alert" style={{ marginTop: 14 }}>{error}</p>}
      {notice && <p className="admin-notice" role="status" style={{ marginTop: 14 }}>{notice}</p>}
      {loading && !referrals && <div style={{ marginTop: 14 }}><LoadingState label="Loading referral data" /></div>}
      {error && !referrals && <div style={{ marginTop: 14 }}><ErrorState detail={error} onRetry={reload} /></div>}

      {referrals && <div className="dashboard-grid" style={{ marginTop: 14 }}>
        <section className="panel" aria-labelledby="referral-code-title">
          <div className="panel-header"><h2 id="referral-code-title">Your referral code</h2>
            <span className="panel-meta">{referrals.referrals.length} invited</span></div>
          {referralLink ? <>
            <p className="page-note">Your code: <strong>{referrals.referral_code}</strong></p>
            <p className="page-note">Share link: <code>{referralLink}</code></p>
            <div className="heading-actions">
              <button className="button button-subtle" type="button" onClick={() => copyCode(referrals.referral_code!)}>Copy code</button>
              <button className="button button-subtle" type="button" onClick={() => copyLink(referralLink)}>Copy link</button>
              <button className="button" type="button" onClick={() => shareReferral(referrals.referral_code!, referralLink)}>Share</button>
            </div>
          </> : <p className="page-note">No referral code is available for this account.</p>}
          <p className="page-note">Earned {money(referrals.commission_balance.earned_usd_cents)} ·
            available {money(referrals.commission_balance.available_usd_cents)} ·
            paid {money(referrals.commission_balance.paid_usd_cents)}</p>
        </section>

        <section className="panel" aria-labelledby="referred-users-title">
          <div className="panel-header"><h2 id="referred-users-title">Referred users</h2></div>
          {referrals.referrals.length === 0 ? <EmptyState title="No referrals yet" detail="Share your code to invite a new account." /> :
            <div className="table-scroll"><table className="admin-table">
              <thead><tr><th scope="col">Account</th><th scope="col">Joined</th>
                <th scope="col">Attribution</th><th scope="col">Commission</th></tr></thead>
              <tbody>{referrals.referrals.map((item) => <tr key={item.referral_id}>
                <td>{item.referred_username ?? item.referred_user_id}</td>
                <td>{when(item.created_at)}</td>
                <td><span className={`tag ${referralTone(item.status)}`}>{item.status ?? 'confirmed'}</span></td>
                <td>{money(item.earned_usd_cents)}</td>
              </tr>)}</tbody>
            </table></div>}
        </section>

        <section className="panel" aria-labelledby="commission-ledger-title">
          <div className="panel-header"><h2 id="commission-ledger-title">Commission history</h2></div>
          {referrals.commissions.length === 0 ? <EmptyState title="No commissions yet"
            detail={`A ${rate}% commission is recorded only after a signed payment webhook verifies a referred user's payment.`} /> :
            <div className="table-scroll"><table className="admin-table">
              <thead><tr><th scope="col">Earned</th><th scope="col">Amount</th>
                <th scope="col">Rate</th><th scope="col">Status</th></tr></thead>
              <tbody>{referrals.commissions.map((item) => <tr key={item.commission_id}>
                <td>{when(item.earned_at)}</td>
                <td>{money(item.amount_usd_cents)}</td>
                <td>{item.rate_bps / 100}%</td>
                <td><span className={`tag ${commissionTone(item.status)}`}>{item.status}</span></td>
              </tr>)}</tbody>
            </table></div>}
        </section>
      </div>}

      {withdrawals && <section className="panel" style={{ marginTop: 14 }} aria-labelledby="withdraw-title">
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
          <table className="admin-table withdrawal-table">
            <thead><tr><th scope="col">Requested</th><th scope="col">Amount</th>
              <th scope="col">Status</th><th scope="col">Payout reference</th></tr></thead>
            <tbody>{withdrawals.items.map((item) => <tr key={item.withdrawal_id}>
              <td data-label="Requested">{when(item.requested_at)}</td>
              <td data-label="Amount">{money(item.amount_usd_cents)} {item.currency}</td>
              <td data-label="Status"><span className={`tag ${item.status === 'paid' ? 'tone-good' : item.status === 'rejected' ? 'tone-short' : 'tone-warn'}`}>{item.status}</span></td>
              <td data-label="Payout reference">{item.payout_reference ?? '—'}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </section>}
    </>}
  </section>;
}
