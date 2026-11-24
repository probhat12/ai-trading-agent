import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { SignalRecord } from '../api/contracts';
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

export function AnalyticsPage() {
  const [records, setRecords] = useState<SignalRecord[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);

  const load = useCallback(async (controller: AbortController) => {
    setLoading(true);
    setError(null);
    try {
      const result = await loadAllSignals(controller.signal);
      if (!controller.signal.aborted) setRecords(result);
    } catch (reason) {
      if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setError(reason);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller);
    return () => controller.abort();
  }, [load, retry]);

  const summary = useMemo(() => records === null ? null : summarizeSignals(records), [records]);
  const offline = error instanceof ApiError && error.kind === 'offline';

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
      </div>
      <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Descriptive summaries use persisted signal lifecycle statuses only. Active signals are never counted as wins or losses. No live prices, backtests, or simulated performance are included.</p></div>
    </>}
  </section>;
}
