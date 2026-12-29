import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { ApiError, api } from '../api/client';
import type { LifecycleEvent, Quote, SignalPublication, SignalRecord } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { RiskCalculator } from '../components/RiskCalculator';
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
function delayedDetection(event: LifecycleEvent) {
  if (!event.detected_at) return null;
  const delay = Date.parse(event.detected_at) - Date.parse(event.occurred_at);
  return Number.isFinite(delay) && delay > 60_000 ? delay : null;
}
function EventItem({ event }: { event: LifecycleEvent }) {
  const delay = delayedDetection(event);
  return <li className="lifecycle-event"><span className="event-marker" /><div className="event-content"><div className="event-title"><strong>{event.event_type.replaceAll('_', ' ')}</strong><time dateTime={event.occurred_at}>{formatTimestamp(event.occurred_at)}</time></div>{delay !== null && <p className="event-detected">Market time above; the backend detected it {formatTimestamp(event.detected_at as string)} ({Math.round(delay / 60_000)} min later, e.g. after downtime or a replay).</p>}{event.candle_key && <p>Candle: <code>{event.candle_key}</code></p>}{Object.keys(event.details).length > 0 && <dl className="event-details">{Object.entries(event.details).map(([key, value]) => <div key={key}><dt>{key.replaceAll('_', ' ')}</dt><dd>{detailValue(value)}</dd></div>)}</dl>}</div></li>;
}
function QuoteCard({ quote, error }: { quote: Quote | null; error: string | null }) {
  const tone = quote?.status === 'live' ? 'tone-good' : quote?.status === 'stale' ? 'tone-warn' : 'tone-muted';
  return <section className="panel detail-quote">
    <div className="panel-heading"><div><span className="eyebrow">CURRENT QUOTE</span><h2>Latest provider value</h2></div>
      {quote && <span className={`tag ${tone}`}>{quote.status}</span>}</div>
    {error ? <p className="chart-note chart-warning">Current quote unavailable: {error}</p>
      : !quote ? <LoadingState label="Loading current quote" />
        : <div className="chart-stat-strip">
          <span><small>PRICE · {quote.source.replaceAll('_', ' ').toUpperCase()}</small><strong>{number(quote.price)}</strong></span>
          <span><small>BID / ASK</small><strong>{number(quote.bid)} / {number(quote.ask)}</strong></span>
          <span><small>CHANGE</small><strong className={(quote.change_pct ?? 0) >= 0 ? 'quote-up' : 'quote-down'}>{quote.change_pct === null ? '—' : `${quote.change_pct > 0 ? '+' : ''}${quote.change_pct.toFixed(2)}%`}</strong></span>
          <span><small>RECEIVED</small><strong>{quote.received_at ? formatTimestamp(quote.received_at) : '—'}</strong></span>
        </div>}
    {quote && quote.status !== 'live' && quote.reason && <p className="chart-note chart-warning">{quote.reason}</p>}
    <p className="chart-note">This is the current provider quote, not the price recorded when the signal was generated.</p>
  </section>;
}
function Plan({ signal }: { signal: SignalRecord }) {
  if (signal.direction === 'WAIT') return <p className="levels-empty">No entry or risk plan is recorded for this WAIT signal.</p>;
  const profile = signal.risk_profile;
  const rows: Array<[string, string]> = [
    ['Entry zone', signal.entry_low === null || signal.entry_high === null ? '—' : `${number(signal.entry_low)} – ${number(signal.entry_high)}`],
    ['Stop-loss (suggested)', number(signal.stop_loss)], ['Target 1', number(signal.target1)], ['Target 2', number(signal.target2)],
    ['Target 3', number(signal.target3 ?? null)],
    ['Risk per unit', number(signal.risk_per_unit)], ['Reward / risk (gross)', signal.reward_risk === null ? '—' : `${signal.reward_risk.toFixed(3)}R`],
    ['Reward / risk (net of est. costs)', profile?.net_reward_risk == null ? '—' : `${profile.net_reward_risk.toFixed(3)}R`],
    ['Target 2 reward / risk', signal.target2_reward_risk === null ? '—' : `${signal.target2_reward_risk.toFixed(3)}R`],
    ['Target 3 reward / risk', signal.target3_reward_risk == null ? '—' : `${signal.target3_reward_risk.toFixed(3)}R`],
    ['Market regime', signal.market_regime ?? profile?.market_context?.regime ?? '—'],
    ['Volatility regime', profile?.market_context?.volatility_regime ?? '—'],
    ['Low-volatility quality', profile?.market_context?.low_volatility_quality === undefined ? '—' : profile.market_context.low_volatility_quality ? 'Yes (quality note)' : 'No'],
  ];
  return <>
    <div className="detail-level-grid">{rows.map(([label, value]) => <div className="detail-level" key={label}><small>{label}</small><strong>{value}</strong></div>)}</div>
    {(signal.stop_explanation || profile?.stop?.explanation) && <div className="stop-explanation"><small>WHY THIS STOP INVALIDATES THE SETUP</small><p>{signal.stop_explanation ?? profile?.stop?.explanation}</p>{profile?.stop && <span>Source: {profile.stop.source.replaceAll('_', ' ')} · {profile.stop.distance_percent.toFixed(2)}% from entry{profile.stop.atr_multiple != null ? ` · ${profile.stop.atr_multiple.toFixed(2)} ATR` : ''}</span>}</div>}
    {profile?.warnings && profile.warnings.length > 0 && <div className="risk-warnings"><small>RISK WARNINGS</small><ul className="plain-list">{profile.warnings.map((warning, index) => <li key={`${index}-${warning}`}>{warning}</li>)}</ul></div>}
    {profile?.market_context?.notes && profile.market_context.notes.length > 0 && <div className="risk-warnings"><small>MARKET CONTEXT NOTES</small><ul className="plain-list">{profile.market_context.notes.map((note, index) => <li key={`${index}-${note}`}>{note}</li>)}</ul></div>}
  </>;
}
function rValue(value: unknown) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
  return `${value >= 0 ? '+' : ''}${value.toFixed(3)}R`;
}
function boolValue(value: unknown) {
  return value === true ? 'Yes' : value === false ? 'No' : 'Not available';
}
function ForwardObservationPanel({ excursion, paper }: { excursion: Record<string, unknown> | null; paper: Record<string, unknown> | null }) {
  const hasExcursion = Boolean(excursion);
  const hasPaper = Boolean(paper);
  const ex = excursion ?? {};
  const pa = paper ?? {};
  return <section className="panel detail-span">
    <div className="panel-heading"><div><span className="eyebrow">FORWARD OBSERVATION</span><h2>Recorded outcome tracking</h2></div>
      <span className="count-chip">{hasExcursion ? 'Observed' : 'No observation'}</span></div>
    {!hasExcursion && !hasPaper && <EmptyState title="No forward observation recorded" detail="MFE, MAE, target touches and paper outcomes appear after the backend records them. Missing data is never filled with zero." />}
    {hasExcursion && <>
      <div className="detail-level-grid">
        <div className="detail-level"><small>MFE</small><strong>{rValue(ex.mfe_r)}</strong></div>
        <div className="detail-level"><small>MAE</small><strong>{rValue(ex.mae_r)}</strong></div>
        <div className="detail-level"><small>GROSS R AT CLOSE</small><strong>{rValue(ex.gross_r_at_close)}</strong></div>
        <div className="detail-level"><small>NET R AT CLOSE</small><strong>{rValue(ex.net_r_at_close)}</strong></div>
        <div className="detail-level"><small>LAST OBSERVED</small><strong>{typeof ex.last_observed_at === 'string' ? formatTimestamp(ex.last_observed_at) : '—'}</strong></div>
        <div className="detail-level"><small>BARS OBSERVED</small><strong>{typeof ex.bar_count === 'number' ? ex.bar_count : '—'}</strong></div>
      </div>
      <div className="outcome-status-strip">
        <span>TP1 touched: {boolValue(ex.target1_touched)}</span>
        <span>TP2 touched: {boolValue(ex.target2_touched)}</span>
        <span>TP3 touched: {boolValue(ex.target3_touched)}</span>
        <span>TP1 approached: {boolValue(ex.target1_approached)}</span>
        <span>TP2 approached: {boolValue(ex.target2_approached)}</span>
        <span>TP3 approached: {boolValue(ex.target3_approached)}</span>
      </div>
      <div className="outcome-status-strip">
        <span>Ambiguous: {boolValue(ex.ambiguous)}</span>
        <span>Gap count: {typeof ex.gap_count === 'number' ? ex.gap_count : '—'}</span>
        <span>Post-stop target touched: {boolValue(ex.post_stop_target_touched)}</span>
      </div>
      {Array.isArray(ex.gap_details) && ex.gap_details.length > 0 && <p className="chart-note">Gaps: {ex.gap_details.map((gap) => typeof gap === 'object' && gap !== null ? JSON.stringify(gap) : String(gap)).join('; ')}</p>}
      <p className="chart-note">MFE and MAE are observed extremes. They do not imply profitability, and missing prices are never interpolated.</p>
    </>}
    {hasPaper && <>
      <h3>Paper observation</h3>
      <div className="detail-level-grid">
        <div className="detail-level"><small>STATUS</small><strong>{typeof pa.status === 'string' ? pa.status.replaceAll('_', ' ') : '—'}</strong></div>
        <div className="detail-level"><small>ENTRY PRICE</small><strong>{typeof pa.entry_price === 'number' ? number(pa.entry_price) : '—'}</strong></div>
        <div className="detail-level"><small>EXIT PRICE</small><strong>{typeof pa.exit_price === 'number' ? number(pa.exit_price) : '—'}</strong></div>
        <div className="detail-level"><small>REALISED R</small><strong>{rValue(pa.net_r ?? pa.realized_r)}</strong></div>
        <div className="detail-level"><small>GROSS R</small><strong>{rValue(pa.gross_r)}</strong></div>
        <div className="detail-level"><small>AVERAGE COST R</small><strong>{rValue(pa.average_cost_r)}</strong></div>
      </div>
      <p className="chart-note">Simulated execution from market candles. No real orders and no exchange execution.</p>
    </>}
  </section>;
}

function SignalDetails({ signal, events, publication, excursion, paper, quote, quoteError }: { signal: SignalRecord; events: LifecycleEvent[]; publication: SignalPublication | null; excursion: Record<string, unknown> | null; paper: Record<string, unknown> | null; quote: Quote | null; quoteError: string | null }) {
  const entries = useMemo(() => ordered(events), [events]);
  const contextual = signal.reasons.filter((reason) => reason.startsWith('NEWS CONTEXT') || reason.startsWith('WHALE CONTEXT'));
  const technical = signal.reasons.filter((reason) => !contextual.includes(reason));
  const contextualStrategy = signal.strategy_name.startsWith('contextual_market_analysis');
  return <>
    <div className="detail-hero panel"><div className={`decision-mark decision-${signal.direction.toLowerCase()}`}>{signal.direction === 'LONG' ? '↗' : signal.direction === 'SHORT' ? '↘' : '—'}</div><div className="detail-hero-main"><span className="eyebrow">{signal.market_type.toUpperCase()} · {signal.timeframe}</span><h1>{signal.symbol}</h1><p>{signal.instrument_id} · Strategy: {signal.strategy_name}</p></div><div className="detail-hero-tags"><span className={`tag tone-${signal.direction.toLowerCase()}`}>{signal.direction}</span><span className={`tag ${signal.status === 'active' ? 'tone-good' : signal.status === 'stopped_out' ? 'tone-short' : 'tone-muted'}`}>{signal.status.replaceAll('_', ' ')}</span></div></div>
    <QuoteCard quote={quote} error={quoteError} />
    <div className="detail-grid">
      <section className="panel detail-span"><div className="panel-heading"><div><span className="eyebrow">RISK PLAN</span><h2>Levels and reward / risk</h2><p className="section-note">Suggested stop-loss, structural and measured-move targets, reward/risk after illustrative costs, and market context. No entry is forced when a sensible stop or target cannot be built.</p></div></div><Plan signal={signal} /></section>
      <RiskCalculator signal={signal} />
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">ANALYSIS</span><h2>{contextualStrategy ? 'Contextual reasoning' : 'Recorded reasons'}</h2><p className="section-note">{contextualStrategy ? 'Structure (BOS/CHOCH), liquidity sweeps, volume, market regime and multi-timeframe alignment recorded by the contextual engine. Evidence balance is not a probability or a win-rate.' : 'Rule-based evidence, not a calibrated probability or win-rate. News and tracked-account notes are contextual only.'}</p></div></div>{technical.length ? <ul className="plain-list">{technical.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul> : !contextual.length ? <EmptyState title="No reasons recorded" /> : null}{contextual.length > 0 && <div className="signal-context"><h3>External context · informational only</h3><ul className="plain-list">{contextual.map((reason, index) => <li key={`${index}-${reason}`}>{reason}</li>)}</ul></div>}</section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">INVALIDATION</span><h2>Conditions</h2></div></div>{signal.invalidation_conditions.length ? <ul className="plain-list">{signal.invalidation_conditions.map((condition, index) => <li key={`${index}-${condition}`}>{condition}</li>)}</ul> : <EmptyState title="No conditions recorded" />}<p className="chart-note">Lifecycle evaluation uses completed 15m candle highs and lows, so the stop is triggered by a touch even when the candle closes back inside the range. Conditions recorded before this wording was corrected keep their original text.</p></section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">PROVENANCE</span><h2>Provider and source timestamps</h2></div></div><dl className="metadata-grid"><div><dt>Provider</dt><dd>{signal.provider}</dd></div>
      <div><dt>Strategy version</dt><dd>{signal.strategy_version ?? '—'}</dd></div>
      <div><dt>Strategy commit</dt><dd>{signal.strategy_commit ?? '—'}</dd></div>
      <div><dt>Leverage options</dt><dd>{signal.risk_profile?.account_defaults?.leverage_options?.length ? signal.risk_profile.account_defaults.leverage_options.join('x, ') + 'x' : '—'}</dd></div>{publication && <><div><dt>Publication check</dt><dd>{publication.entry_status.replaceAll('_', ' ')} · {formatTimestamp(publication.checked_at)}</dd></div><div><dt>Publication quote</dt><dd>{publication.quote_price === null ? '—' : `${number(publication.quote_price)} · ${publication.provider}`}{publication.quote_age_seconds === null ? '' : ` · ${Math.round(publication.quote_age_seconds)}s old`}</dd></div></>}<div><dt>Created</dt><dd>{formatTimestamp(signal.created_at)}</dd></div><div><dt>Generated</dt><dd>{formatTimestamp(signal.generated_at)}</dd></div><div><dt>Expires</dt><dd>{formatTimestamp(signal.expires_at)}</dd></div><div><dt>Status updated</dt><dd>{formatTimestamp(signal.status_updated_at)}</dd></div>{Object.entries(signal.data_sources).map(([key, value]) => <div key={`source-${key}`}><dt>Source · {key}</dt><dd>{value}</dd></div>)}{Object.entries(signal.data_as_of).map(([key, value]) => <div key={`asof-${key}`}><dt>Source time · {key}</dt><dd>{formatTimestamp(value)} · {signal.data_age_seconds[key] === undefined ? 'age unavailable' : `${signal.data_age_seconds[key]}s old`}</dd></div>)}</dl></section>
      <section className="panel detail-span"><div className="panel-heading"><div><span className="eyebrow">LIFECYCLE</span><h2>Event history</h2><p className="section-note">Event times are market times. When the backend observed an event much later, the detection time is shown separately. The status badge above is the current API status snapshot.</p></div><span className="count-chip">{entries.length} events</span></div>{entries.length ? <ol className="event-timeline">{entries.map((event) => <EventItem key={event.event_id} event={event} />)}</ol> : <EmptyState title="No lifecycle events" detail="No events were returned for this signal." />}</section>
      <ForwardObservationPanel excursion={excursion} paper={paper} />
      <section className="panel detail-span"><div className="panel-heading"><div><span className="eyebrow">INDICATORS</span><h2>Recorded values</h2></div></div><pre className="json-values">{JSON.stringify(signal.indicators, null, 2)}</pre></section>
    </div>
  </>;
}

export function SignalDetailPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const { signalId = '' } = useParams();
  const [data, setData] = useState<{ signal: SignalRecord; events: LifecycleEvent[]; publication: SignalPublication | null; excursion: Record<string, unknown> | null; paper_observation: Record<string, unknown> | null } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);
  const [quote, setQuote] = useState<Quote | null>(null);
  const [quoteError, setQuoteError] = useState<string | null>(null);
  const load = useCallback(async (controller: AbortController) => {
    setLoading(true); setError(null);
    try {
      const result = await api.signalDetail(signalId, { signal: controller.signal });
      if (!controller.signal.aborted) setData({
        signal: result.signal, events: result.events, publication: result.publication,
        excursion: result.excursion ?? null, paper_observation: result.paper_observation ?? null,
      });
    } catch (reason) {
      if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setError(reason);
    } finally { if (!controller.signal.aborted) setLoading(false); }
  }, [signalId]);
  useEffect(() => { if (guest) { setLoading(false); return; } const controller = new AbortController(); void load(controller); return () => controller.abort(); }, [guest, load, retry]);
  useEffect(() => {
    if (!data) return;
    const controller = new AbortController();
    setQuote(null);
    setQuoteError(null);
    void api.marketQuotes([data.signal.symbol], data.signal.market_type, { signal: controller.signal })
      .then((response) => { if (!controller.signal.aborted) setQuote(response.items[0] ?? null); })
      .catch((reason: unknown) => {
        if (controller.signal.aborted || (reason instanceof ApiError && reason.kind === 'aborted')) return;
        setQuoteError(reason instanceof Error ? reason.message : 'The quote service could not be reached.');
      });
    return () => controller.abort();
  }, [data]);
  const notFound = error instanceof ApiError && error.kind === 'http' && error.status === 404;
  if (guest) return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL RECORD <span className="eyebrow-line" /></span><h1>Signal detail</h1><p>Read-only record and append-only lifecycle events.</p></div><Link className="button" to="/signals">← Signal history</Link></div>
    <GuestLock title="Sign in or create an account to view signal details."
      detail="Signal entries, stops, targets, lifecycle events and recorded indicators are available to signed-in members with an active trial or subscription." />
  </section>;
  return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL RECORD <span className="eyebrow-line" /></span><h1>Signal detail</h1><p>Read-only record and append-only lifecycle events.</p></div><Link className="button" to="/signals">← Signal history</Link></div>
    {loading ? <div className="panel"><LoadingState label="Loading signal detail" /></div> : error ? <div className="panel"><ErrorState title={notFound ? 'Signal not found' : 'Could not load signal detail'} detail={notFound ? 'No signal record exists for this identifier.' : error instanceof Error ? error.message : 'The service could not be reached.'} onRetry={() => setRetry((n) => n + 1)} /></div> : data ? <SignalDetails signal={data.signal} events={data.events} publication={data.publication} excursion={data.excursion} paper={data.paper_observation} quote={quote} quoteError={quoteError} /> : <div className="panel"><EmptyState title="Signal detail unavailable" /></div>}
  </section>;
}
