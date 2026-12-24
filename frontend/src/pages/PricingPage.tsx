import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import type { BillingPlans } from '../api/contracts';
import { useAuth } from '../auth/AuthContext';
import { ErrorState, LoadingState } from '../components/States';

const usd = (cents: number) => `$${(cents / 100).toFixed(2)}`;

export function PricingPage() {
  const auth = useAuth();
  const [plans, setPlans] = useState<BillingPlans | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    api.billingPlans()
      .then((value) => { if (active) setPlans(value); })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Pricing could not be loaded.');
      });
    return () => { active = false; };
  }, []);

  return <section className="page-content">
    <div className="page-heading">
      <div>
        <span className="eyebrow">PLANS</span>
        <h1>Simple pricing</h1>
        <p>Public market data is free. Premium analysis starts with a 30-day trial, then a monthly subscription.</p>
      </div>
      <div className="heading-actions">
        {auth.user ? <Link className="button" to="/billing">Open billing</Link> :
          <><Link className="button" to="/register">Start free trial</Link>
            <Link className="button button-subtle" to="/login">Sign in</Link></>}
      </div>
    </div>

    {error && <ErrorState detail={error} onRetry={() => window.location.reload()} />}
    {!plans && !error && <LoadingState label="Loading plans" />}

    {plans && <div className="dashboard-grid">
      <section className="panel" aria-labelledby="free-plan-title">
        <div className="panel-header"><h2 id="free-plan-title">Public</h2><span className="count-chip">Free</span></div>
        <p className="page-note">No account needed.</p>
        <ul className="public-list">
          <li><span>Market quotes and movers</span><span>Included</span></li>
          <li><span>Charts and candle history</span><span>Included</span></li>
          <li><span>Live signals, scanner, predictions</span><span>Premium</span></li>
        </ul>
      </section>
      <section className="panel" aria-labelledby="premium-plan-title">
        <div className="panel-header"><h2 id="premium-plan-title">Premium</h2>
          <span className="count-chip">{usd(plans.plan.price_usd_cents)} / month</span></div>
        <p className="page-note">{plans.plan.trial_days}-day trial for each new self-registered account.
          After the trial, {usd(plans.plan.price_usd_cents)} per {plans.plan.subscription_days} days.</p>
        <ul className="public-list">
          <li><span>Live signals and scanner</span><span>Included</span></li>
          <li><span>Predictions, news, whales, perpetuals</span><span>Included</span></li>
          <li><span>Referral commission</span><span>{plans.plan.commission_rate_bps / 100}% of paid revenue</span></li>
        </ul>
        <p className="page-note">{plans.note} Provider mode: <strong>{plans.provider.mode}</strong>.</p>
        {!auth.user && <Link className="button" to="/register">Create account</Link>}
      </section>
    </div>}
    <p className="page-note">Referral codes are optional. A referral does not change the price for the invited user.</p>
  </section>;
}
