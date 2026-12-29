import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ApiError, api } from '../api/client';
import type { Decision, OperationalHealth, SignalAnalyticsResponse, SignalRecord, SignalScanDiagnostics, SignalStatus } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { SignalHistoryCard } from '../components/SignalHistoryCard';

const PAGE_SIZE = 25;
const statuses: SignalStatus[] = ['active', 'target_reached', 'stopped_out', 'invalidated', 'expired'];
const EMPTY_FEED = 'No actionable signals right now. Market conditions do not meet entry criteria.';
const EMPTY_HISTORY = 'No historical signals match these filters yet.';
const VIEWS: { key: 'live' | 'history'; label: string }[] = [
  { key: 'live', label: 'Live Signals' },
  { key: 'history', label: 'Historical Signals' },
];

function nextDate(date: string) {
  const value = new Date(`${date}T00:00:00Z`);
  value.setUTCDate(value.getUTCDate() + 1);
  return value.toISOString();
}

const stamp = (value: string | null | undefined) => {
  if (!value) return 'Not recorded';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Not recorded' : date.toLocaleString();
};
const rValue = (value: number | null | undefined) =>
  value === null || value === undefined ? 'Not available yet' : `${value.toFixed(3)}R`;

function EngineOperationPanel({ health, healthError, diagnostics, analytics }: {
  health: OperationalHealth | null; healthError: unknown;
  diagnostics: SignalScanDiagnostics | null; analytics: SignalAnalyticsResponse | null;
}) {
  const job = health?.jobs.signals ?? null;
  const scan = diagnostics?.scan ?? null;
  const byMarket = analytics?.forward.by_market;
  const schedulerLabel = healthError ? 'Scheduler status unavailable'
    : !job ? 'Loading scheduler status' : job.running ? 'Scheduler running'
      : job.enabled ? 'Scheduler not running' : 'Scheduler disabled';
  const schedulerTone = schedulerLabel === 'Scheduler running' ? 'tag tone-good'
    : schedulerLabel === 'Loading scheduler status' ? 'tag tone-muted' : 'tag tone-warn';
  const spot = byMarket?.spot;
  const perp = byMarket?.perpetual;
  const coverage = scan ? {
    discovered: scan.discovered ?? scan.universe_size,
    evaluated: scan.assets_scanned ?? scan.successfully_scanned,
    unavailable: scan.unavailable_assets ?? 0,
  } : null;
  return <div className="panel" aria-label="Signal engine status">
    <div className="panel-heading"><div><span className="eyebrow">ENGINE STATUS</span>
      <h2>Scanner, coverage and generated signals</h2></div>
      <span className={schedulerTone}>{schedulerLabel}</span></div>
    <h3>1. Scanner health</h3>
    {healthError ? <p className="panel-footnote">Scheduler health is unavailable. {healthError instanceof Error ? healthError.message : ''}</p>
      : !job ? <p className="panel-footnote">Loading scheduler health.</p> : <>
        <div className="scan-summary" aria-label="Scanner health">
          <div><small>RUNNING</small><strong>{job.running ? 'Yes' : 'No'}</strong></div>
          <div><small>CYCLES RECORDED</small><strong>{job.cycle_count}</strong></div>
          <div><small>LAST SUCCESS</small><strong>{stamp(job.last_success_at)}</strong></div>
          <div><small>LAST COMPLETED CYCLE</small><strong>{stamp(job.last_completed_at)}</strong></div>
          <div><small>LATEST ERROR</small><strong>{job.last_error_type ?? 'None'}</strong></div>
        </div>
        <p className="panel-footnote">Last signal generation: {stamp(job.last_signal_generation_at)}. Availability: {job.availability}.</p>
      </>}
    <h3>2. Market coverage (spot scanner)</h3>
    {!scan ? <p className="panel-footnote">Coverage is unavailable because no completed scan has been recorded.</p>
      : <>
        <div className="scan-summary" aria-label="Spot market coverage">
          <div><small>CRYPTO TARGETS</small><strong>{scan.crypto_targets}</strong></div>
          <div><small>FOREX TARGETS</small><strong>{scan.forex_targets}</strong></div>
          <div><small>DISCOVERED</small><strong>{coverage?.discovered ?? 'Unavailable'}</strong></div>
          <div><small>EVALUATED</small><strong>{coverage?.evaluated ?? 'Unavailable'}</strong></div>
          <div><small>UNAVAILABLE</small><strong>{coverage?.unavailable ?? 'Unavailable'}</strong></div>
          <div><small>UNIVERSE STALE</small><strong>{scan.universe_stale ? 'Yes' : 'No'}</strong></div>
        </div>
        <p className="panel-footnote">Evaluated means the scanner reached a decision. It does not mean a signal was generated. Perpetual coverage is on the Perpetuals page.</p>
      </>}
    <h3>3. Signal generation (LONG and SHORT only)</h3>
    {!byMarket ? <p className="panel-footnote">Generation breakdown is not available from the analytics service yet. No counts are inferred.</p>
      : <div className="scan-summary" aria-label="Generated signals by market">
        <div><small>SPOT LONG</small><strong>{spot?.generated_long ?? 'Unavailable'}</strong></div>
        <div><small>SPOT SHORT</small><strong>{spot?.generated_short ?? 'Unavailable'}</strong></div>
        <div><small>PERPETUAL LONG</small><strong>{perp?.generated_long ?? 'Unavailable'}</strong></div>
        <div><small>PERPETUAL SHORT</small><strong>{perp?.generated_short ?? 'Unavailable'}</strong></div>
      </div>}
    <p className="panel-footnote">Counts include only stored LONG and SHORT signals. Scanner assessments and WAIT decisions are never counted as generated signals.</p>
    <h3>4. WAIT and rejected evaluations</h3>
    {!diagnostics ? <p className="panel-footnote">Diagnostics are unavailable.</p> : !scan
      ? <p className="panel-footnote">No scan diagnostic is recorded. WAIT evaluations are never counted as actionable signals.</p>
      : <>
        <div className="scan-summary" aria-label="Rejected evaluations">
          <div><small>REJECTED / WAIT EVALUATIONS</small><strong>{(scan.rejected_candidates ?? scan.rejected ?? 0).toLocaleString()}</strong></div>
          <div><small>STORED LEGACY WAIT ROWS</small><strong>{diagnostics.stored_wait_evaluations.toLocaleString()}</strong></div>
        </div>
        {diagnostics.rejection_reasons?.length
          ? <ul aria-label="Rejection reasons">{diagnostics.rejection_reasons.map((entry) =>
            <li key={entry.reason}>{entry.reason.replaceAll('_', ' ')}: {entry.count}</li>)}</ul>
          : <p className="panel-footnote">Per-reason rejection counts are not available yet. The condition table below shows which entry conditions failed.</p>}
      </>}
  </div>;
}

function ScanDiagnostics({ diagnostics, error }: { diagnostics: SignalScanDiagnostics | null; error: unknown }) {
  if (error) {
    return <div className="panel scan-diagnostics"><div className="panel-heading"><div><span className="eyebrow">SCAN DIAGNOSTICS</span><h2>Entry conditions</h2></div></div>
      <p className="panel-footnote">Aggregate scan diagnostics are unavailable. {error instanceof Error ? error.message : 'Try refreshing.'}</p></div>;
  }
  if (!diagnostics) {
    return <div className="panel scan-diagnostics" aria-busy="true"><div className="panel-heading"><div><span className="eyebrow">SCAN DIAGNOSTICS</span><h2>Entry conditions</h2></div></div>
      <LoadingState label="Loading scan diagnostics" /></div>;
  }
  const scan = diagnostics.scan;
  if (!scan) {
    return <div className="panel scan-diagnostics"><div className="panel-heading"><div><span className="eyebrow">SCAN DIAGNOSTICS</span><h2>Entry conditions</h2></div></div>
      <p className="panel-footnote">No completed scan has been recorded yet. WAIT evaluations stay in diagnostics and are never shown as trading signals.</p></div>;
  }
  const conditions = Object.entries(scan.condition_stats ?? {});
  const discoverySkipped = scan.discovery_skipped ?? 0;
  return <div className="panel scan-diagnostics">
    <div className="panel-heading"><div><span className="eyebrow">SCAN DIAGNOSTICS</span><h2>Entry conditions</h2></div>
      <span className="count-chip">{diagnostics.stored_wait_evaluations.toLocaleString()} legacy WAIT evaluations</span></div>
    <div className="scan-summary" aria-label="Scan coverage">
      <div><small>TOTAL SCANNED</small><strong>{scan.attempted.toLocaleString()}</strong></div>
      <div><small>ACTIONABLE</small><strong>{(scan.actionable ?? scan.generated).toLocaleString()}</strong></div>
      <div><small>REJECTED</small><strong>{(scan.rejected_candidates ?? scan.rejected ?? 0).toLocaleString()}</strong></div>
      <div><small>UNAVAILABLE</small><strong>{(scan.unavailable_assets ?? (scan.failed + scan.skipped + scan.market_closed + scan.budget_denied)).toLocaleString()}</strong></div>
      {discoverySkipped > 0 && <div><small>SKIPPED AT DISCOVERY</small><strong>{discoverySkipped.toLocaleString()}</strong></div>}
    </div>
    {discoverySkipped > 0 && <p className="panel-footnote">
      Unavailable includes {discoverySkipped.toLocaleString()} asset{discoverySkipped === 1 ? '' : 's'} that discovery could not map to a supported provider pair, so the scanner never evaluated them. The Scanner page lists each skipped asset with its reason.
    </p>}
    {conditions.length ? <div className="condition-table" role="table" aria-label="Entry condition pass and fail counts">
      <div className="condition-row condition-head" role="row"><span role="columnheader">Condition</span><span role="columnheader">Passed</span><span role="columnheader">Failed</span><span role="columnheader">Not evaluated</span></div>
      {conditions.map(([key, stat]) => <div className="condition-row" role="row" key={key}>
        <span role="cell">{stat.label}</span>
        <span role="cell" className="condition-passed">{stat.passed}</span>
        <span role="cell" className="condition-failed">{stat.failed}</span>
        <span role="cell">{stat.not_evaluated}</span>
      </div>)}
    </div> : <p className="panel-footnote">Per-condition counts appear after the next scan cycle.</p>}
    <p className="panel-footnote">Diagnostics are aggregate only. WAIT setups never become active trading signals and are excluded from the feed below. Candidates can also be blocked by portfolio limits: open positions, same-direction positions, one position per symbol, correlated exposure and aggregate account risk.</p>
  </div>;
}

export function SignalsPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [view, setView] = useState<'live' | 'history'>('live');
  const [direction, setDirection] = useState<Decision | ''>('');
  const [includeWait, setIncludeWait] = useState(false);
  const [status, setStatus] = useState<SignalStatus | ''>('');
  const [symbol, setSymbol] = useState('');
  const [marketType, setMarketType] = useState<'crypto' | 'forex' | ''>('');
  const [fromDate, setFromDate] = useState('');
  const [untilDate, setUntilDate] = useState('');
  const [pageIndex, setPageIndex] = useState(0);
  const [refreshKey, setRefreshKey] = useState(0);
  const [records, setRecords] = useState<SignalRecord[] | null>(null);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [diagnostics, setDiagnostics] = useState<SignalScanDiagnostics | null>(null);
  const [diagnosticsError, setDiagnosticsError] = useState<unknown>(null);
  const [analytics, setAnalytics] = useState<SignalAnalyticsResponse | null>(null);
  const [health, setHealth] = useState<OperationalHealth | null>(null);
  const [healthError, setHealthError] = useState<unknown>(null);

  const invalidDates = Boolean(fromDate && untilDate && fromDate > untilDate);
  const hasFilters = Boolean(direction || status || symbol.trim() || marketType || fromDate || untilDate);
  const query = useMemo(() => ({
    limit: PAGE_SIZE,
    offset: pageIndex * PAGE_SIZE,
    view,
    direction: direction || undefined,
    include_wait: includeWait || undefined,
    status: status || undefined,
    symbol: symbol.trim() || undefined,
    market_type: marketType || undefined,
    from: fromDate ? `${fromDate}T00:00:00Z` : undefined,
    until: untilDate ? nextDate(untilDate) : undefined,
  }), [direction, fromDate, marketType, pageIndex, status, symbol, untilDate, view]);

  useEffect(() => {
    if (guest) { setRecords(null); setTotal(0); setLoading(false); setError(null); return; }
    if (invalidDates) { setRecords(null); setLoading(false); setError(null); return; }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      setLoading(true);
      setError(null);
      void api.signals(query, { signal: controller.signal }).then((page) => {
        if (controller.signal.aborted) return;
        setRecords(page.items);
        setTotal(page.total);
      }).catch((reason: unknown) => {
        if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setError(reason);
      }).finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    }, symbol.trim() ? 250 : 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [guest, invalidDates, query, refreshKey]);

  useEffect(() => {
    if (guest) { setDiagnostics(null); setDiagnosticsError(null); return; }
    const controller = new AbortController();
    setDiagnosticsError(null);
    void api.signalDiagnostics({ signal: controller.signal }).then((value) => {
      if (!controller.signal.aborted) setDiagnostics(value);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted && !(reason instanceof ApiError && reason.kind === 'aborted')) setDiagnosticsError(reason);
    });
    return () => controller.abort();
  }, [guest, refreshKey]);

  useEffect(() => {
    if (guest) { setAnalytics(null); return; }
    const controller = new AbortController();
    void api.signalAnalytics({ signal: controller.signal }).then((value) => {
      if (!controller.signal.aborted) setAnalytics(value);
    }).catch(() => { if (!controller.signal.aborted) setAnalytics(null); });
    return () => controller.abort();
  }, [guest, refreshKey]);

  useEffect(() => {
    if (guest || typeof api.operationalHealth !== 'function') { setHealth(null); setHealthError(null); return; }
    const controller = new AbortController();
    setHealthError(null);
    void api.operationalHealth().then((value) => {
      if (!controller.signal.aborted) setHealth(value);
    }).catch((reason: unknown) => {
      if (!controller.signal.aborted) { setHealth(null); setHealthError(reason); }
    });
    return () => controller.abort();
  }, [guest, refreshKey]);

  useEffect(() => {
    if (guest) return;
    // Newly generated signals appear without a manual page reload. Refresh
    // only while the tab is visible so background tabs do not poll the API.
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') setRefreshKey((n) => n + 1);
    }, 60_000);
    const onVisibility = () => {
      if (document.visibilityState === 'visible') setRefreshKey((n) => n + 1);
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', onVisibility); };
  }, [guest]);

  const updateFilter = (apply: () => void) => {
    apply();
    setPageIndex(0);
    setRecords(null);
    setTotal(0);
    setLoading(true);
  };
  const clearFilters = () => {
    setDirection(''); setStatus(''); setSymbol(''); setMarketType(''); setFromDate(''); setUntilDate(''); setIncludeWait(false); setPageIndex(0); setRecords(null); setTotal(0); setLoading(true);
  };
  const changeView = (next: 'live' | 'history') => {
    if (next === view) return;
    setView(next); setPageIndex(0); setRecords(null); setTotal(0); setLoading(true);
  };
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const offline = error instanceof ApiError && error.kind === 'offline';

  if (guest) return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL WORKSPACE <span className="eyebrow-line" /></span><h1>Latest signals</h1>
      <p>Qualified BUY and SELL setups with a complete entry, stop-loss, take-profit and risk/reward plan. WAIT evaluations stay in diagnostics.</p></div>
      <div className="heading-actions"><Link className="button" to="/register">Start free trial</Link></div></div>
    <GuestLock title="Sign in or create an account to access live signals."
      detail="Live signals, historical setups, stops, targets and scan diagnostics are available to signed-in members with an active trial or subscription. Public charts and market data stay open." />
    <div className="guest-preview-grid">
      <section className="panel guest-preview-card"><span className="eyebrow">LIVE SIGNALS</span><h2>Actionable setups</h2><p>Current qualified setups with entry zones, stop-loss, targets and reward-to-risk context.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">HISTORY</span><h2>Signal archive</h2><p>Closed, expired and invalidated setups with append-only lifecycle records for review.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">DIAGNOSTICS</span><h2>Entry conditions</h2><p>Aggregate scanner results show why candidates passed or failed without exposing trade instructions.</p><span className="tag tone-warn">MEMBERS</span></section>
    </div>
  </section>;

  return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL WORKSPACE <span className="eyebrow-line" /></span><h1>Latest signals</h1><p>Qualified BUY and SELL setups with a complete entry, stop-loss, take-profit and risk/reward plan. WAIT evaluations stay in diagnostics.</p></div><div className="heading-actions"><button className="button button-refresh" onClick={() => setRefreshKey((n) => n + 1)} disabled={loading}><span className={loading ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh</button></div></div>
    <div className="signal-view-tabs" role="tablist" aria-label="Signal views">
      {VIEWS.map((item) => <button key={item.key} type="button" role="tab" aria-selected={view === item.key}
        className={`button ${view === item.key ? 'is-active' : ''}`} onClick={() => changeView(item.key)}>{item.label}</button>)}
    </div>
    <p className="panel-footnote">{view === 'live'
      ? 'Live Signals: active setups that have not expired. These are current suggested plans, not fill guarantees.'
      : 'Historical Signals: closed, expired or invalidated setups kept for review. They are not current trading instructions.'}</p>
    <EngineOperationPanel health={health} healthError={healthError}
      diagnostics={diagnostics} analytics={analytics} />
    <ScanDiagnostics diagnostics={diagnostics} error={diagnosticsError} />
    {analytics && <div className="panel signal-lifecycle" aria-label="Signal lifecycle summary">
      <div className="panel-heading"><div><span className="eyebrow">SIGNAL LIFECYCLE</span><h2>Recorded outcomes</h2></div>
        <span className="count-chip">{analytics.forward.total_observed_signals} observed</span></div>
      <div className="scan-summary" aria-label="Lifecycle counts">
        <div><small>ACTIVE / UNRESOLVED</small><strong>{analytics.forward.active_unresolved}</strong></div>
        <div><small>TARGET REACHED</small><strong>{analytics.forward.target_reached}</strong></div>
        <div><small>STOPPED OUT</small><strong>{analytics.forward.stopped_out}</strong></div>
        <div><small>EXPIRED</small><strong>{analytics.forward.expired}</strong></div>
        <div><small>INVALIDATED</small><strong>{analytics.forward.invalidated}</strong></div>
      </div>
      <div className="scan-summary" aria-label="Target touches">
        <div><small>TP1 TOUCHED</small><strong>{analytics.forward.excursion.target1_touched}</strong></div>
        <div><small>TP2 TOUCHED</small><strong>{analytics.forward.excursion.target2_touched}</strong></div>
        <div><small>TP3 TOUCHED</small><strong>{analytics.forward.excursion.target3_touched}</strong></div>
        <div><small>AVG MFE</small><strong>{rValue(analytics.forward.excursion.average_mfe_r)}</strong></div>
        <div><small>AVG MAE</small><strong>{rValue(analytics.forward.excursion.average_mae_r)}</strong></div>
        <div><small>REALISED R (GROSS)</small><strong>{rValue(analytics.forward.excursion.gross_expectancy_r)}</strong></div>
        <div><small>NET R</small><strong>{rValue(analytics.forward.excursion.net_expectancy_r)}</strong></div>
      </div>
      <p className="panel-footnote">Forward performance comes from {analytics.forward.excursion.expectancy_sample_size ?? 0} closed observation(s). Sample quality: {analytics.forward.sample_quality.note} Values show "Not available yet" until a real observation exists; they are never shown as zero.</p>
      <p className="panel-footnote">Lifecycle counts come from recorded backend observations. TP touches can overlap: one signal may touch TP1, TP2 and TP3. Active signals are never counted as wins or losses. Small samples are descriptive only.</p>
    </div>}
    <div className="panel signal-filters" aria-label="Signal filters">
      <label>Direction<select aria-label="Direction filter" value={direction} onChange={(e) => updateFilter(() => setDirection(e.target.value as Exclude<Decision, 'WAIT'> | ''))}><option value="">All actionable</option><option value="LONG">BUY / LONG</option><option value="SHORT">SELL / SHORT</option><option value="WAIT">WAIT decisions</option></select></label>
      <label>Lifecycle<select aria-label="Lifecycle status filter" value={status} onChange={(e) => updateFilter(() => setStatus(e.target.value as SignalStatus | ''))}><option value="">All statuses</option>{statuses.map((item) => <option key={item} value={item}>{item.replaceAll('_', ' ')}</option>)}</select></label>
      <label>Symbol<input aria-label="Symbol filter" value={symbol} placeholder="e.g. BTC/USDT" onChange={(e) => updateFilter(() => setSymbol(e.target.value))} /></label>
      <label>Market type<select aria-label="Market type filter" value={marketType} onChange={(e) => updateFilter(() => setMarketType(e.target.value as 'crypto' | 'forex' | ''))}><option value="">All markets</option><option value="crypto">Crypto</option><option value="forex">Forex</option></select></label>
      <label>Created from<input aria-label="Created from" type="date" value={fromDate} onChange={(e) => updateFilter(() => setFromDate(e.target.value))} /></label>
      <label>Created through<input aria-label="Created through" type="date" value={untilDate} onChange={(e) => updateFilter(() => setUntilDate(e.target.value))} /></label>
      <label className="signal-wait-toggle"><input type="checkbox" checked={includeWait} onChange={(event) => updateFilter(() => setIncludeWait(event.target.checked))} /> Include WAIT decisions</label>
      <button className="button clear-filters" onClick={clearFilters}>Clear filters</button>
    </div>
    {invalidDates && <p className="filter-validation" role="alert">Start date must be on or before end date.</p>}
    <div className="history-summary"><strong>{loading && records === null ? 'Loading records…' : `${total.toLocaleString()} actionable records`}</strong><span>{total ? `Page ${pageIndex + 1} of ${pageCount} · ${Math.min(pageIndex * PAGE_SIZE + 1, total)}–${Math.min((pageIndex + 1) * PAGE_SIZE, total)} shown` : `Page ${pageIndex + 1} · ${PAGE_SIZE} per page`}</span></div>
    {offline && <div className="offline-banner"><span className="status-dot" /><div><strong>Signal service is offline</strong><p>History could not be refreshed. Try again when the API is available.</p></div></div>}
    {loading && records === null ? <div className="panel"><LoadingState label="Loading signal history" /></div> : error ? <div className="panel"><ErrorState title={offline ? 'Signal history unavailable' : 'Could not load signal history'} detail={error instanceof Error ? error.message : 'The service could not be reached.'} onRetry={() => setRefreshKey((n) => n + 1)} /></div> : !records?.length ? <div className="panel">{hasFilters ? <EmptyState title="No signals match these filters" detail="Clear or adjust filters to browse actionable records." /> : <EmptyState title={view === 'live' ? EMPTY_FEED : EMPTY_HISTORY} detail={view === 'live' ? 'WAIT evaluations are kept for scan diagnostics and are never displayed as active signals.' : 'Try the Live Signals view or clear the filters.'} />}</div> : <div className="history-list" aria-live="polite">{records.map((signal) => <SignalHistoryCard key={signal.signal_id} signal={signal} />)}</div>}
    <nav className="pagination" aria-label="Signal history pages"><button className="button" disabled={pageIndex === 0 || loading} onClick={() => { setRecords(null); setTotal(0); setLoading(true); setPageIndex((n) => Math.max(0, n - 1)); }}>← Previous</button><span>{total ? `Page ${pageIndex + 1} of ${pageCount}` : 'No records'}</span><button className="button" disabled={loading || (pageIndex + 1) * PAGE_SIZE >= total} onClick={() => { setRecords(null); setTotal(0); setLoading(true); setPageIndex((n) => n + 1); }}>Next →</button></nav>
    <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Signal records are historical analysis. A displayed direction does not represent a current market quote or an instruction to trade.</p></div>
  </section>;
}
