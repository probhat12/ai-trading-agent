import { Link } from 'react-router-dom';
import type { SignalRecord } from '../api/contracts';

function price(value: number | null) {
  return value === null ? '—' : new Intl.NumberFormat(undefined, { maximumSignificantDigits: 8 }).format(value);
}

export function ageSince(value: string, now = Date.now()) {
  const timestamp = Date.parse(value);
  if (!Number.isFinite(timestamp)) return 'Age unavailable';
  const seconds = Math.max(0, Math.floor((now - timestamp) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

export function formatTimestamp(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Timestamp unavailable' : new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date) + ' UTC';
}

export function SignalHistoryCard({ signal }: { signal: SignalRecord }) {
  const directionClass = signal.direction.toLowerCase();
  return <article className="history-card">
    <div className="history-card-top">
      <span className={`decision-mark decision-${directionClass}`}>{signal.direction === 'LONG' ? '↗' : signal.direction === 'SHORT' ? '↘' : '—'}</span>
      <div className="history-instrument"><strong>{signal.symbol}</strong><span>{signal.instrument_id} · {signal.market_type.toUpperCase()}</span></div>
      <span className={`tag tone-${directionClass}`}>{signal.direction}</span>
      <span className={`tag lifecycle-tag ${signal.status === 'active' || signal.status === 'target_reached' ? 'tone-good' : signal.status === 'stopped_out' ? 'tone-short' : 'tone-muted'}`}>{signal.status.replaceAll('_', ' ')}</span>
    </div>
    <div className="history-levels">
      {signal.direction === 'WAIT' ? <span className="levels-empty">{signal.reasons.length ? `No entry or risk plan. Rejection reason: ${signal.reasons[0]}` : 'No entry or risk plan recorded.'}</span> : <>
        <span><small>ENTRY ZONE</small>{signal.entry_low === null || signal.entry_high === null ? '—' : `${price(signal.entry_low)} – ${price(signal.entry_high)}`}</span>
        <span><small>STOP-LOSS</small>{price(signal.stop_loss)}</span>
        <span><small>TARGET 1</small>{price(signal.target1)}</span>
        <span><small>TARGET 2</small>{price(signal.target2)}</span>
        <span><small>TARGET 3</small>{price(signal.target3 ?? null)}</span>
        <span><small>RISK / REWARD</small>{signal.reward_risk === null ? '—' : `${signal.reward_risk.toFixed(2)}R`}</span>
        <span><small>NET R / R</small>{signal.risk_profile?.net_reward_risk == null ? '—' : `${signal.risk_profile.net_reward_risk.toFixed(2)}R`}</span>
        {signal.market_regime && <span><small>REGIME</small>{signal.market_regime.replaceAll('_', ' ')}</span>}
      </>}
    </div>
    {signal.stop_explanation && <p className="history-stop-note"><strong>Stop {price(signal.stop_loss)}:</strong> {signal.stop_explanation}</p>}
    <div className="history-card-bottom"><span>{signal.timeframe}</span><span title={formatTimestamp(signal.created_at)}>{formatTimestamp(signal.created_at)} · {ageSince(signal.created_at)}</span><span>{signal.provider}{signal.strategy_version ? ` · ${signal.strategy_version}` : ''}</span><Link className="detail-link" to={`/signals/${encodeURIComponent(signal.signal_id)}`}>View details <span aria-hidden="true">→</span></Link></div>
  </article>;
}
