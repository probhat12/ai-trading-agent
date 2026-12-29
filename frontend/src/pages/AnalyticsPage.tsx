import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { LegacyAnalytics, SignalAnalyticsResponse, SignalRecord } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { MIN_WIN_RATE_SAMPLE, summarizeSignals } from './analytics';

const PAGE_SIZE = 100;

async function loadAllSignals(signal: AbortSignal): Promise<SignalRecord[]> {
  const records: SignalRecord[] = [];
  const ids = new Set<string>();
  let offset = 0;
  let expectedTotal: number | null = null;
  while (expectedTotal === null || offset < expectedTotal) {
    const page = await api.signals({ limit: PAGE_SIZE, offset }, { signal });
    if (signal.aborted) throw new ApiError('The request was superseded.', 'aborted');
    if (expectedTotal === null) expectedTotal = page.total;
    if (page.total !== expectedTotal || page.offset !== offset || (page.items.length === 0 && offset < expectedTotal)) {
      throw new Error('The signal history changed while analytics loaded. Refresh to try again.');
    }
    for (const item of page.items) {
      if (ids.has(item.signal_id)) throw new Error('The API returned overlapping history pages. Refresh to try again.');
      ids.add(item.signal_id);
      records.push(item);
    }
    offset += page.items.length;
  }
  if (records.length !== expectedTotal) throw new Error('The API returned an incomplete signal history page set.');
  return records;
}

function Metric({ label, value, detail, tone = '' }: { label: string; value: string; detail: string; tone?: string }) {
  return <article className="metric-card analytics-metric"><div className="metric-top"><span className="metric-label">{label}</span><span className={`analytics-mark ${tone}`} aria-hidden="true">•</span></div><strong className="metric-value">{value}</strong><div className="metric-detail">{detail}</div></article>;
}

function groupTargetShare(targets: number, stops: number) {
  const sample = targets + stops;
  return sample < MIN_WIN_RATE_SAMPLE ? `— · n=${sample}` : `${((targets / sample) * 100).toFixed(1)}% · n=${sample}`;
}

function DirectionBreakdown({ counts, total }: { counts: ReturnType<typeof summarizeSignals>['directionCounts']; total: number }) {
  const entries = [
    { label: 'LONG', value: counts.LONG, tone: 'direction-long' },
    { label: 'SHORT', value: counts.SHORT, tone: 'direction-short' },
    { label: 'WAIT', value: counts.WAIT, tone: 'direction-wait' },
    { label: 'Unclassified', value: counts.unknown, tone: 'direction-unknown' },
  ];
  return <div className="analytics-bars">{entries.map((entry) => <div className="analytics-bar-row" key={entry.label}>
    <div className="analytics-bar-label"><span>{entry.label}</span><strong>{entry.value}</strong></div>
    <div className="analytics-track" role="img" aria-label={`${entry.label}: ${entry.value} of ${total}`}><span className={entry.tone} style={{ width: `${total ? (entry.value / total) * 100 : 0}%` }} /></div>
  </div>)}</div>;
}

function OutcomeTimeline({ months }: { months: ReturnType<typeof summarizeSignals>['monthlyOutcomes'] }) {
  if (!months.length) return <EmptyState title="No recorded price outcomes" detail="Target and stop outcomes will appear here when the API records them." />;
  const max = Math.max(...months.map((item) => item.targetReached + item.stoppedOut), 1);
  return <div className="outcome-chart" role="img" aria-label="Recorded target and stop outcomes by month using status update timestamps">
    <div className="chart-legend"><span><i className="legend-target" />Target reached</span><span><i className="legend-stop" />Stopped out</span></div>
    <div className="outcome-columns">{months.map((item) => {
      const total = item.targetReached + item.stoppedOut;
      const height = Math.max(8, (total / max) * 100);
      const targetHeight = total ? (item.targetReached / total) * 100 : 0;
      return <div className="outcome-column" key={item.month}>
        <div className="outcome-column-count" style={{ bottom: `calc(${height}% + 4px)` }}>{total}</div>
        <div className="outcome-column-track" style={{ height: `${height}%` }} title={`${item.targetReached} target reached, ${item.stoppedOut} stopped out`}>
          <span className="outcome-segment-target" style={{ height: `${targetHeight}%` }} />
          <span className="outcome-segment-stop" style={{ height: `${100 - targetHeight}%` }} />
        </div>
        <span className="outcome-month">{new Intl.DateTimeFormat(undefined, { month: 'short', year: '2-digit', timeZone: 'UTC' }).format(new Date(`${item.month}-01T00:00:00Z`))}</span>
      </div>;
    })}</div>
    <p className="section-note">Recorded lifecycle outcomes, grouped by API status update month. No price series or simulations are used.</p>
  </div>;
}

function formatR(value: number | null | undefined) {
  return value === null || value === undefined ? '—' : `${value >= 0 ? '+' : ''}${value.toFixed(3)}R`;
}

function formatPercent(value: number | null | undefined) {
  return value === null || value === undefined ? '—' : `${(value * 100).toFixed(1)}%`;
}

function formatHours(value: number | null | undefined) {
  return value === null || value === undefined ? '—' : `${value.toFixed(2)}h`;
}

function formatTimestamp(value: string | null | undefined) {
  if (!value) return '—';
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) ? parsed.toISOString().replace('T', ' ').slice(0, 16) + ' UTC' : '—';
}

function formatPrice(value: number | null | undefined) {
  return value === null || value === undefined ? '—' : value.toLocaleString(undefined, { maximumFractionDigits: 8 });
}

function LegacyCohortPanel({ legacy }: { legacy: LegacyAnalytics }) {
  return <section className="panel analytics-span legacy-cohort-panel">
    <div className="panel-heading"><div><span className="eyebrow">LEGACY / UNVERSIONED · EXCLUDED</span><h2>Legacy cohort</h2></div><span className="count-chip">n = {legacy.total_observed_signals}</span></div>
    <p className="section-note">{legacy.note}</p>
    {legacy.signals.length === 0 ? <p className="section-note">No legacy signals are stored.</p> : <div className="analytics-table-wrap"><table className="analytics-table"><thead><tr><th>Symbol</th><th>Side</th><th>Status</th><th>MFE</th><th>MAE</th><th>Tracking start</th><th>Baseline price</th><th>Reason</th></tr></thead><tbody>{legacy.signals.map((item) => <tr key={item.signal_id}><td>{item.symbol}</td><td>{item.direction}</td><td>{item.status}</td><td>{formatR(item.mfe_r)}</td><td>{formatR(item.mae_r)}</td><td>{formatTimestamp(item.tracking_started_at)}</td><td>{formatPrice(item.tracking_start_price)}</td><td>{item.legacy_reason}</td></tr>)}</tbody></table></div>}
    <p className="section-note">Legacy MFE/MAE preserve the original excursion outcome. They are not primary forward expectancy. The tracking start and baseline are a separate legacy observation and do not move the original entry.</p>
  </section>;
}

function ForwardMeasurementPanel({ analytics }: { analytics: SignalAnalyticsResponse }) {
  const { forward, legacy_unversioned: legacy, historical_backtest: historical } = analytics;
  const excursion = forward.excursion;
  const paper = forward.paper;
  const versions = Object.entries(forward.strategy_versions).map(([name, count]) => `${name} (${count})`).join(', ') || '—';
  const commits = Object.entries(forward.strategy_commits).map(([commit, count]) => `${commit} (${count})`).join(', ') || '—';
  return <>
    <div className="analytics-summary-line"><strong>Forward paper observations</strong><span>{forward.total_observed_signals} observed · sample n={forward.sample_quality.sample_size} · {formatTimestamp(forward.observation_period.first_signal_at)} → {formatTimestamp(forward.observation_period.last_observation_at)}</span></div>
    {forward.total_observed_signals === 0 && <p className="section-note">No forward-cohort signals yet. The primary cohort starts with newly generated signals that store an exact strategy version and commit. Legacy signals are listed separately below.</p>}
    <div className="analytics-metric-grid">
      <Metric label="TOTAL OBSERVED" value={forward.total_observed_signals.toLocaleString()} detail="Signals observed in the forward window" tone="blue" />
      <Metric label="ACTIVE / UNRESOLVED" value={(forward.active_unresolved + paper.unresolved).toLocaleString()} detail={`${forward.active_unresolved} lifecycle active · ${paper.unresolved} paper unresolved`} tone="violet" />
      <Metric label="FORWARD TARGETS" value={forward.target_reached.toLocaleString()} detail="Recorded lifecycle outcomes" tone="mint" />
      <Metric label="FORWARD STOPS" value={forward.stopped_out.toLocaleString()} detail={`${forward.expired_or_invalidated} expired or invalidated`} tone="amber" />
      <Metric label="AVG MFE" value={formatR(excursion.average_mfe_r)} detail={`n=${excursion.signals_with_observations} observed signals`} tone="mint" />
      <Metric label="AVG MAE" value={formatR(excursion.average_mae_r)} detail={`n=${excursion.signals_with_observations} observed signals`} tone="amber" />
      <Metric label="STOPPED WITH ≥0.5R FAVOURABLE" value={formatPercent(excursion.stopped_meaningful_favorable_pct)} detail={`${excursion.stopped_meaningful_favorable_count} of ${excursion.stopped_with_excursion} stopped`} tone="blue" />
      <Metric label="APPROACHED TP1 BEFORE STOP" value={formatPercent(excursion.stopped_approached_tp1_pct)} detail={`${excursion.stopped_approached_tp1_count} of ${excursion.stopped_with_excursion} stopped`} tone="violet" />
      <Metric label="AVG TIME TO MFE / MAE" value={`${formatHours(excursion.average_time_to_mfe_hours)} / ${formatHours(excursion.average_time_to_mae_hours)}`} detail="Time from entry to observed extreme" tone="blue" />
      <Metric label="GROSS / NET EXPECTANCY" value={`${formatR(excursion.gross_expectancy_r)} / ${formatR(excursion.net_expectancy_r)}`} detail={`n=${excursion.expectancy_sample_size} closed observations`} tone="mint" />
    </div>
    <div className="analytics-grid">
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">FORWARD SAMPLE QUALITY</span><h2>Sample and data quality</h2></div><span className={`count-chip ${forward.sample_quality.reliable ? '' : 'analytics-warn-chip'}`}>{forward.sample_quality.reliable ? 'Threshold met' : 'Small sample'}</span></div>
        <p className="section-note">{forward.sample_quality.note}</p>
        <div className="outcome-status-strip"><span>Strategy versions: {versions}</span><span>Commits: {commits}</span></div>
        <div className="outcome-status-strip"><span>{excursion.ambiguous_signals} ambiguous signal(s)</span><span>{excursion.signals_with_gaps} signal(s) with gaps ({excursion.gap_count} gaps)</span><span>{excursion.post_stop_target_touched} reached a target after a stop</span></div>
        <p className="section-note">Target touches: TP1 {excursion.target1_touched}, TP2 {excursion.target2_touched}, TP3 {excursion.target3_touched}. Approached: TP1 {excursion.target1_approached}, TP2 {excursion.target2_approached}, TP3 {excursion.target3_approached}. Missing prices are never interpolated.</p>
      </section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">SIMULATED PAPER TEST</span><h2>Paper observation outcomes</h2></div><span className="count-chip">n = {paper.total_observations}</span></div>
        <p className="section-note">Simulated execution from market candles. No real orders. Limit/zone entries are not assumed to fill.</p>
        <div className="outcome-status-strip"><span>{paper.unresolved} unresolved</span><span>{paper.closed_target} target</span><span>{paper.closed_stop} stop</span><span>{paper.expired_unfilled + paper.closed_unfilled} unfilled closed</span></div>
        <p className="section-note">Paper gross / net expectancy: {formatR(paper.gross_expectancy_r)} / {formatR(paper.net_expectancy_r)} (n={paper.expectancy_sample_size}). Average cost {formatR(paper.average_cost_r)}: fees {formatR(paper.average_fees_r)}, slippage {formatR(paper.average_slippage_r)}, spread {formatR(paper.average_spread_r)}. Funding: not available (spot candles).</p>
        <p className="section-note">Cost source: {paper.cost_source}. {paper.ambiguous_observations} ambiguous paper observation(s).</p>
      </section>
      <section className="panel analytics-span"><div className="panel-heading"><div><span className="eyebrow">HISTORICAL REPLAY · SEPARATE</span><h2>Reconstructed historical backtest</h2></div><span className="count-chip">n = {historical.closed_trades}</span></div>
        <p className="section-note">{historical.note}</p>
        <div className="analytics-table-wrap"><table className="analytics-table"><thead><tr><th>Source</th><th>Signals</th><th>Closed</th><th>Stops</th><th>Targets</th><th>Gross R</th><th>Net R</th><th>MFE R</th><th>MAE R</th></tr></thead><tbody><tr><td>{historical.label}</td><td>{historical.signals}</td><td>{historical.closed_trades}</td><td>{historical.stopped_out}</td><td>{historical.target_reached}</td><td>{historical.gross_expectancy_r.toFixed(3)}</td><td>{historical.net_expectancy_r.toFixed(3)}</td><td>{historical.mfe_mean_r.toFixed(3)}</td><td>{historical.mae_mean_r.toFixed(3)}</td></tr></tbody></table></div>
        <p className="section-note">Period {historical.period.first_signal} → {historical.period.last_signal}. Label: reconstructed historical candles. Not mixed with forward paper observations. {historical.cost_model}.</p>
      </section>
    </div>
    <LegacyCohortPanel legacy={legacy} />
  </>;
}

export function AnalyticsPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [records, setRecords] = useState<SignalRecord[] | null>(null);
  const [analytics, setAnalytics] = useState<SignalAnalyticsResponse | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);

  const load = useCallback(async (controller: AbortController) => {
    setLoading(true);
    setError(null);
    try {
      const [result, analyticsResult] = await Promise.all([
        loadAllSignals(controller.signal),
        api.signalAnalytics({ signal: controller.signal }),
      ]);
      if (!controller.signal.aborted) { setRecords(result); setAnalytics(analyticsResult); }
    } catch (reason) {
      if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setError(reason);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (guest) { setLoading(false); return; }
    const controller = new AbortController();
    void load(controller);
    return () => controller.abort();
  }, [guest, load, retry]);

  const summary = useMemo(() => records === null ? null : summarizeSignals(records), [records]);
  const strategyBreakdown = useMemo(() => {
    if (!records) return [];
    const map = new Map<string, { strategy: string; total: number; targetReached: number; stoppedOut: number; active: number }>();
    for (const record of records) {
      const strategy = record.strategy_name?.trim() || 'Unknown strategy';
      const bucket = map.get(strategy) ?? { strategy, total: 0, targetReached: 0, stoppedOut: 0, active: 0 };
      bucket.total += 1;
      if (record.status === 'target_reached') bucket.targetReached += 1;
      else if (record.status === 'stopped_out') bucket.stoppedOut += 1;
      else if (record.status === 'active') bucket.active += 1;
      map.set(strategy, bucket);
    }
    return [...map.values()].sort((a, b) => b.total - a.total || a.strategy.localeCompare(b.strategy));
  }, [records]);
  const exchangeBreakdown = useMemo(() => {
    if (!records) return [];
    const map = new Map<string, { exchange: string; total: number; targetReached: number; stoppedOut: number; active: number }>();
    for (const record of records) {
      const instrument = record.instrument_id?.trim() || '';
      const exchange = instrument.includes(':') ? instrument.split(':')[0] : (record.provider?.trim() || 'Unknown');
      const bucket = map.get(exchange) ?? { exchange, total: 0, targetReached: 0, stoppedOut: 0, active: 0 };
      bucket.total += 1;
      if (record.status === 'target_reached') bucket.targetReached += 1;
      else if (record.status === 'stopped_out') bucket.stoppedOut += 1;
      else if (record.status === 'active') bucket.active += 1;
      map.set(exchange, bucket);
    }
    return [...map.values()].sort((a, b) => b.total - a.total || a.exchange.localeCompare(b.exchange));
  }, [records]);
  const offline = error instanceof ApiError && error.kind === 'offline';

  if (guest) return <section className="page-content analytics-page">
    <div className="page-heading"><div><span className="eyebrow">HISTORICAL RECORDS <span className="eyebrow-line" /></span><h1>Signal analytics</h1><p>Descriptive summaries of stored signal records and recorded lifecycle outcomes.</p></div></div>
    <div className="analytics-metric-grid">
      {['Total signals', 'Lifecycle closed', 'Target reached', 'Stopped out'].map((label) => <article className="metric-card analytics-metric guest-preview-card" key={label}>
        <div className="metric-top"><span className="metric-label">{label.toUpperCase()}</span><span className="analytics-mark" aria-hidden="true">•</span></div>
        <strong className="metric-value">—</strong><div className="metric-detail">Members only</div>
      </article>)}
    </div>
    <GuestLock title="Sign in or create an account to unlock advanced analytics."
      detail="Signal analytics, forward measurement outcomes, paper observations and historical baselines are available to signed-in members with an active trial or subscription." />
    <div className="guest-preview-grid">
      <section className="panel guest-preview-card"><span className="eyebrow">FORWARD MEASUREMENT</span><h2>Outcome tracking</h2><p>MFE and MAE excursions, target touches and stop outcomes recorded after publication.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">PAPER OBSERVATIONS</span><h2>Simulated execution</h2><p>Clearly labeled paper results. No exchange execution and no account connection.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">SAMPLE QUALITY</span><h2>Honest baselines</h2><p>Small samples are shown descriptively, never as a win forecast.</p><span className="tag tone-warn">MEMBERS</span></section>
    </div>
  </section>;

  return <section className="page-content analytics-page">
    <div className="page-heading"><div><span className="eyebrow">HISTORICAL RECORDS <span className="eyebrow-line" /></span><h1>Signal analytics</h1><p>Descriptive summaries of stored signal records and recorded lifecycle outcomes.</p></div><div className="heading-actions"><button className="button button-refresh" onClick={() => setRetry((value) => value + 1)} disabled={loading}><span className={loading ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh</button></div></div>
    {loading && records === null ? <div className="panel"><LoadingState label="Loading recorded signal history" /></div> : error ? <div className="panel"><ErrorState title={offline ? 'Analytics unavailable' : 'Could not load analytics'} detail={error instanceof Error ? error.message : 'The signal service could not be reached.'} onRetry={() => setRetry((value) => value + 1)} /></div> : summary && summary.total === 0 ? <div className="panel"><EmptyState title="No signal records yet" detail="Analytics will appear after the API has stored signal records." /></div> : summary && <>
      <div className="analytics-summary-line"><strong>{summary.total.toLocaleString()} recorded signals</strong><span>{summary.evaluatedOutcomes} with explicit target or stop outcome · {summary.missingStatus} missing status</span></div>
      <div className="analytics-metric-grid">
        <Metric label="TOTAL SIGNALS" value={summary.total.toLocaleString()} detail="All stored records fetched from GET /signals" tone="blue" />
        <Metric label="LIFECYCLE CLOSED" value={summary.closed.toLocaleString()} detail={`${summary.active} active / unresolved · ${summary.missingStatus} unclassified`} tone="violet" />
        <Metric label="TARGET REACHED" value={summary.targetReached.toLocaleString()} detail="Explicit recorded target outcomes" tone="mint" />
        <Metric label="STOPPED OUT" value={summary.stoppedOut.toLocaleString()} detail="Explicit recorded stop outcomes" tone="amber" />
      </div>
      {analytics && <ForwardMeasurementPanel analytics={analytics} />}
      <div className="analytics-grid">
        <section className="panel analytics-rate-panel"><div className="panel-heading"><div><span className="eyebrow">RECORDED OUTCOMES</span><h2>Target reached share</h2></div><span className="count-chip">n = {summary.evaluatedOutcomes}</span></div>
          {summary.targetShare === null ? <p className="analytics-unavailable">{summary.targetShareUnavailableReason} Unresolved, expired, and invalidated signals are excluded.</p> : <><strong className="analytics-rate">{(summary.targetShare * 100).toFixed(1)}<small>%</small></strong><p className="section-note">{summary.targetReached} target reached out of {summary.evaluatedOutcomes} explicit target/stop outcomes. Descriptive historical share; not a forecast or profitability measure.</p></>}
          <div className="outcome-status-strip"><span><i className="legend-target" />{summary.targetReached} target reached</span><span><i className="legend-stop" />{summary.stoppedOut} stopped out</span><span>{summary.invalidated + summary.expired} expired / invalidated without price outcome</span></div>
        </section>
        <section className="panel"><div className="panel-heading"><div><span className="eyebrow">SIGNAL MIX</span><h2>By direction</h2></div><span className="count-chip">{summary.total} total</span></div><DirectionBreakdown counts={summary.directionCounts} total={summary.total} /></section>
        <section className="panel analytics-span"><div className="panel-heading"><div><span className="eyebrow">OUTCOME HISTORY</span><h2>Recorded outcomes over time</h2></div></div><OutcomeTimeline months={summary.monthlyOutcomes} /></section>
        <section className="panel analytics-span"><div className="panel-heading"><div><span className="eyebrow">INSTRUMENT BREAKDOWN</span><h2>By symbol and market type</h2></div><span className="count-chip">{summary.breakdown.length} groups</span></div>
          <div className="analytics-table-wrap"><table className="analytics-table"><thead><tr><th>Market</th><th>Symbol</th><th>Signals</th><th>Targets</th><th>Stops</th><th>Target share</th><th>Active</th><th>Other closed</th><th>Unclassified</th></tr></thead><tbody>{summary.breakdown.map((row) => <tr key={`${row.marketType}:${row.symbol}`}><td>{row.marketType}</td><td>{row.symbol}</td><td>{row.total}</td><td>{row.targetReached}</td><td>{row.stoppedOut}</td><td>{groupTargetShare(row.targetReached, row.stoppedOut)}</td><td>{row.active}</td><td>{row.otherClosed}</td><td>{row.unclassified}</td></tr>)}</tbody></table></div>
          <p className="section-note">Target and stop columns count only explicit API lifecycle statuses. Target share is shown only for groups with at least {MIN_WIN_RATE_SAMPLE} recorded target/stop outcomes; otherwise its sample is shown. Expired and invalidated records are closed without price outcomes.</p>
        </section>
        <section className="panel analytics-span"><div className="panel-heading"><div><span className="eyebrow">STRATEGY BREAKDOWN</span><h2>By strategy</h2></div><span className="count-chip">{strategyBreakdown.length} strategies</span></div>
          <div className="analytics-table-wrap"><table className="analytics-table"><thead><tr><th>Strategy</th><th>Signals</th><th>Targets</th><th>Stops</th><th>Target share</th><th>Active</th></tr></thead><tbody>{strategyBreakdown.map((row) => <tr key={row.strategy}><td>{row.strategy}</td><td>{row.total}</td><td>{row.targetReached}</td><td>{row.stoppedOut}</td><td>{row.targetReached + row.stoppedOut >= MIN_WIN_RATE_SAMPLE ? `${((row.targetReached / (row.targetReached + row.stoppedOut)) * 100).toFixed(1)}%` : `— · n=${row.targetReached + row.stoppedOut}`}</td><td>{row.active}</td></tr>)}</tbody></table></div>
          <p className="section-note">Strategy counts and recorded lifecycle statuses only. Realized R and per-strategy expectancy are not provided by the backend; only aggregate forward paper expectancy is available.</p>
        </section>
        <section className="panel analytics-span"><div className="panel-heading"><div><span className="eyebrow">EXCHANGE BREAKDOWN</span><h2>By exchange or instrument prefix</h2></div><span className="count-chip">{exchangeBreakdown.length} groups</span></div>
          <div className="analytics-table-wrap"><table className="analytics-table"><thead><tr><th>Exchange / prefix</th><th>Signals</th><th>Targets</th><th>Stops</th><th>Target share</th><th>Active</th></tr></thead><tbody>{exchangeBreakdown.map((row) => <tr key={row.exchange}><td>{row.exchange}</td><td>{row.total}</td><td>{row.targetReached}</td><td>{row.stoppedOut}</td><td>{row.targetReached + row.stoppedOut >= MIN_WIN_RATE_SAMPLE ? `${((row.targetReached / (row.targetReached + row.stoppedOut)) * 100).toFixed(1)}%` : `— · n=${row.targetReached + row.stoppedOut}`}</td><td>{row.active}</td></tr>)}</tbody></table></div>
          <p className="section-note">Exchange is derived from the instrument identifier prefix (for example binance:BTCUSDT). The backend does not store a separate exchange performance aggregate or realized R by exchange.</p>
        </section>
      </div>
      <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Descriptive summaries use persisted signal lifecycle statuses, forward paper observations, and a separate labelled historical replay. Active signals are never counted as wins or losses. Small samples are shown descriptively only. Paper results are simulated and are not exchange execution.</p></div>
    </>}
  </section>;
}
