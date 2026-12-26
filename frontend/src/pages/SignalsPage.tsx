import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { ApiError, api } from '../api/client';
import type { Decision, SignalRecord, SignalScanDiagnostics, SignalStatus } from '../api/contracts';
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
  const [direction, setDirection] = useState<Exclude<Decision, 'WAIT'> | ''>('');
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

  const invalidDates = Boolean(fromDate && untilDate && fromDate > untilDate);
  const hasFilters = Boolean(direction || status || symbol.trim() || marketType || fromDate || untilDate);
  const query = useMemo(() => ({
    limit: PAGE_SIZE,
    offset: pageIndex * PAGE_SIZE,
    view,
    direction: direction || undefined,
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

  const updateFilter = (apply: () => void) => {
    apply();
    setPageIndex(0);
    setRecords(null);
    setTotal(0);
    setLoading(true);
  };
  const clearFilters = () => {
    setDirection(''); setStatus(''); setSymbol(''); setMarketType(''); setFromDate(''); setUntilDate(''); setPageIndex(0); setRecords(null); setTotal(0); setLoading(true);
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
    <ScanDiagnostics diagnostics={diagnostics} error={diagnosticsError} />
    <div className="panel signal-filters" aria-label="Signal filters">
      <label>Direction<select aria-label="Direction filter" value={direction} onChange={(e) => updateFilter(() => setDirection(e.target.value as Exclude<Decision, 'WAIT'> | ''))}><option value="">All actionable</option><option value="LONG">BUY / LONG</option><option value="SHORT">SELL / SHORT</option></select></label>
      <label>Lifecycle<select aria-label="Lifecycle status filter" value={status} onChange={(e) => updateFilter(() => setStatus(e.target.value as SignalStatus | ''))}><option value="">All statuses</option>{statuses.map((item) => <option key={item} value={item}>{item.replaceAll('_', ' ')}</option>)}</select></label>
      <label>Symbol<input aria-label="Symbol filter" value={symbol} placeholder="e.g. BTC/USDT" onChange={(e) => updateFilter(() => setSymbol(e.target.value))} /></label>
      <label>Market type<select aria-label="Market type filter" value={marketType} onChange={(e) => updateFilter(() => setMarketType(e.target.value as 'crypto' | 'forex' | ''))}><option value="">All markets</option><option value="crypto">Crypto</option><option value="forex">Forex</option></select></label>
      <label>Created from<input aria-label="Created from" type="date" value={fromDate} onChange={(e) => updateFilter(() => setFromDate(e.target.value))} /></label>
      <label>Created through<input aria-label="Created through" type="date" value={untilDate} onChange={(e) => updateFilter(() => setUntilDate(e.target.value))} /></label>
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
