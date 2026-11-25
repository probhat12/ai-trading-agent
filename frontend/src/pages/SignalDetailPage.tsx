import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ApiError, api } from '../api/client';
import type { LifecycleEvent, SignalRecord } from '../api/contracts';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { formatTimestamp } from '../components/SignalHistoryCard';

function number(value: number | null) {
  return value === null ? '—' : new Intl.NumberFormat(undefined, { maximumSignificantDigits: 9 }).format(value);
}
function detailValue(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return String(value);
  return JSON.stringify(value);
}
function ordered(events: LifecycleEvent[]) {
  return [...events].sort((a, b) => Date.parse(a.occurred_at) - Date.parse(b.occurred_at) || a.event_id.localeCompare(b.event_id));
}
function EventItem({ event }: { event: LifecycleEvent }) {
  return <li className="lifecycle-event"><span className="event-marker" /><div className="event-content"><div className="event-title"><strong>{event.event_type.replaceAll('_', ' ')}</strong><time dateTime={event.occurred_at}>{formatTimestamp(event.occurred_at)}</time></div>{event.candle_key && <p>Candle: <code>{event.candle_key}</code></p>}{Object.keys(event.details).length > 0 && <dl className="event-details">{Object.entries(event.details).map(([key, value]) => <div key={key}><dt>{key.replaceAll('_', ' ')}</dt><dd>{detailValue(value)}</dd></div>)}</dl>}</div></li>;
}
function Plan({ signal }: { signal: SignalRecord }) {
  if (signal.direction === 'WAIT') return <p className="levels-empty">No entry or risk plan is recorded for this WAIT signal.</p>;
  return <div className="detail-level-grid">{[
    ['Entry zone', signal.entry_low === null || signal.entry_high === null ? '—' : `${number(signal.entry_low)} – ${number(signal.entry_high)}`],
    ['Stop-loss', number(signal.stop_loss)], ['Target 1', number(signal.target1)], ['Target 2', number(signal.target2)],
    ['Risk per unit', number(signal.risk_per_unit)], ['Reward / risk', signal.reward_risk === null ? '—' : `${signal.reward_risk.toFixed(3)}R`],
    ['Target 2 reward / risk', signal.target2_reward_risk === null ? '—' : `${signal.target2_reward_risk.toFixed(3)}R`],
  ].map(([label, value]) => <div className="detail-level" key={label}><small>{label}</small><strong>{value}</strong></div>)}</div>;
}
function SignalDetails({ signal, events }: { signal: SignalRecord; events: LifecycleEvent[] }) {
  const entries = useMemo(() => ordered(events), [events]);
  const contextual = signal.reasons.filter((reason) => reason.startsWith('NEWS CONTEXT') || reason.startsWith('WHALE CONTEXT'));
  const technical = signal.reasons.filter((reason) => !contextual.includes(reason));
  return <>
    <div className="detail-hero panel"><div className={`decision-mark decision-${signal.direction.toLowerCase()}`}>{signal.direction === 'LONG' ? '↗' : signal.direction === 'SHORT' ? '↘' : '—'}</div><div className="detail-hero-main"><span className="eyebrow">{signal.market_type.toUpperCase()} · {signal.timeframe}</span><h1>{signal.symbol}</h1><p>{signal.instrument_id} · Strategy: {signal.strategy_name}</p></div><div className="detail-hero-tags"><span className={`tag tone-${signal.direction.toLowerCase()}`}>{signal.direction}</span><span className={`tag ${signal.status === 'active' ? 'tone-good' : signal.status === 'stopped_out' ? 'tone-short' : 'tone-muted'}`}>{signal.status.replaceAll('_', ' ')}</span></div></div>
    <div className="detail-grid">
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">RISK PLAN</span><h2>Levels and reward / risk</h2></div></div><Plan signal={signal} /></section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">ANALYSIS</span><h2>Recorded reasons</h2><p className="section-note">Rule-based evidence, not a calibrated probability or win-rate. News and tracked-account notes are contextual only.</p></div></div>{technical.length ? <ul className="plain-list">{technical.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul> : !contextual.length ? <EmptyState title="No reasons recorded" /> : null}{contextual.length > 0 && <div className="signal-context"><h3>External context · informational only</h3><ul className="plain-list">{contextual.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul></div>}</section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">INVALIDATION</span><h2>Conditions</h2></div></div>{signal.invalidation_conditions.length ? <ul className="plain-list">{signal.invalidation_conditions.map((condition, index) => <li key={`${index}-${condition}`}>{condition}</li>)}</ul> : <EmptyState title="No conditions recorded" />}</section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">PROVENANCE</span><h2>Provider and source timestamps</h2></div></div><dl className="metadata-grid"><div><dt>Provider</dt><dd>{signal.provider}</dd></div><div><dt>Created</dt><dd>{formatTimestamp(signal.created_at)}</dd></div><div><dt>Generated</dt><dd>{formatTimestamp(signal.generated_at)}</dd></div><div><dt>Expires</dt><dd>{formatTimestamp(signal.expires_at)}</dd></div><div><dt>Status updated</dt><dd>{formatTimestamp(signal.status_updated_at)}</dd></div>{Object.entries(signal.data_sources).map(([key, value]) => <div key={`source-${key}`}><dt>Source · {key}</dt><dd>{value}</dd></div>)}{Object.entries(signal.data_as_of).map(([key, value]) => <div key={`asof-${key}`}><dt>Source time · {key}</dt><dd>{formatTimestamp(value)} · {signal.data_age_seconds[key] === undefined ? 'age unavailable' : `${signal.data_age_seconds[key]}s old`}</dd></div>)}</dl></section>
      <section className="panel detail-span"><div className="panel-heading"><div><span className="eyebrow">LIFECYCLE</span><h2>Event history</h2><p className="section-note">Only events returned by the API appear here. The status badge above is the current API status snapshot.</p></div><span className="count-chip">{entries.length} events</span></div>{entries.length ? <ol className="event-timeline">{entries.map((event) => <EventItem key={event.event_id} event={event} />)}</ol> : <EmptyState title="No lifecycle events" detail="No events were returned for this signal." />}</section>
      <section className="panel detail-span"><div className="panel-heading"><div><span className="eyebrow">INDICATORS</span><h2>Recorded values</h2></div></div><pre className="json-values">{JSON.stringify(signal.indicators, null, 2)}</pre></section>
    </div>
  </>;
}

export function SignalDetailPage() {
  const { signalId = '' } = useParams();
  const [data, setData] = useState<{ signal: SignalRecord; events: LifecycleEvent[] } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const load = useCallback(async (controller: AbortController) => {
    setLoading(true); setError(null);
    try {
      const result = await api.signalDetail(signalId, { signal: controller.signal });
      if (!controller.signal.aborted) setData(result);
    } catch (reason) {
      if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setError(reason);
    } finally { if (!controller.signal.aborted) setLoading(false); }
  }, [signalId]);
  useEffect(() => { const controller = new AbortController(); void load(controller); return () => controller.abort(); }, [load, retry]);
  const notFound = error instanceof ApiError && error.kind === 'http' && error.status === 404;
  return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL RECORD <span className="eyebrow-line" /></span><h1>Signal detail</h1><p>Read-only record and append-only lifecycle events.</p></div><Link className="button" to="/signals">← Signal history</Link></div>
    {loading ? <div className="panel"><LoadingState label="Loading signal detail" /></div> : error ? <div className="panel"><ErrorState title={notFound ? 'Signal not found' : 'Could not load signal detail'} detail={notFound ? 'No signal record exists for this identifier.' : error instanceof Error ? error.message : 'The service could not be reached.'} onRetry={() => setRetry((n) => n + 1)} /></div> : data ? <SignalDetails signal={data.signal} events={data.events} /> : <div className="panel"><EmptyState title="Signal detail unavailable" /></div>}
  </section>;
}
