import { useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { Decision, SignalRecord, SignalStatus } from '../api/contracts';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { SignalHistoryCard } from '../components/SignalHistoryCard';

const PAGE_SIZE = 25;
const statuses: SignalStatus[] = ['active', 'target_reached', 'stopped_out', 'invalidated', 'expired'];

function nextDate(date: string) {
  const value = new Date(`${date}T00:00:00Z`);
  value.setUTCDate(value.getUTCDate() + 1);
  return value.toISOString();
}

export function SignalsPage() {
  const [direction, setDirection] = useState<Decision | ''>('');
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

  const invalidDates = Boolean(fromDate && untilDate && fromDate > untilDate);
  const query = useMemo(() => ({
    limit: PAGE_SIZE,
    offset: pageIndex * PAGE_SIZE,
    direction: direction || undefined,
    status: status || undefined,
    symbol: symbol.trim() || undefined,
    market_type: marketType || undefined,
    from: fromDate ? `${fromDate}T00:00:00Z` : undefined,
    until: untilDate ? nextDate(untilDate) : undefined,
  }), [direction, fromDate, marketType, pageIndex, status, symbol, untilDate]);

  useEffect(() => {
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
  }, [invalidDates, query, refreshKey]);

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
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const offline = error instanceof ApiError && error.kind === 'offline';

  return <section className="page-content">
    <div className="page-heading"><div><span className="eyebrow">SIGNAL WORKSPACE <span className="eyebrow-line" /></span><h1>Signals</h1><p>Browse stored analysis records and their lifecycle. Read-only history.</p></div><div className="heading-actions"><button className="button button-refresh" onClick={() => setRefreshKey((n) => n + 1)} disabled={loading}><span className={loading ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh</button></div></div>
    <div className="panel signal-filters" aria-label="Signal filters">
      <label>Direction<select aria-label="Direction filter" value={direction} onChange={(e) => updateFilter(() => setDirection(e.target.value as Decision | ''))}><option value="">All directions</option><option value="LONG">LONG</option><option value="SHORT">SHORT</option><option value="WAIT">WAIT</option></select></label>
      <label>Lifecycle<select aria-label="Lifecycle status filter" value={status} onChange={(e) => updateFilter(() => setStatus(e.target.value as SignalStatus | ''))}><option value="">All statuses</option>{statuses.map((item) => <option key={item} value={item}>{item.replaceAll('_', ' ')}</option>)}</select></label>
      <label>Symbol<input aria-label="Symbol filter" value={symbol} placeholder="e.g. BTC/USDT" onChange={(e) => updateFilter(() => setSymbol(e.target.value))} /></label>
      <label>Market type<select aria-label="Market type filter" value={marketType} onChange={(e) => updateFilter(() => setMarketType(e.target.value as 'crypto' | 'forex' | ''))}><option value="">All markets</option><option value="crypto">Crypto</option><option value="forex">Forex</option></select></label>
      <label>Created from<input aria-label="Created from" type="date" value={fromDate} onChange={(e) => updateFilter(() => setFromDate(e.target.value))} /></label>
      <label>Created through<input aria-label="Created through" type="date" value={untilDate} onChange={(e) => updateFilter(() => setUntilDate(e.target.value))} /></label>
      <button className="button clear-filters" onClick={clearFilters}>Clear filters</button>
    </div>
    {invalidDates && <p className="filter-validation" role="alert">Start date must be on or before end date.</p>}
    <div className="history-summary"><strong>{loading && records === null ? 'Loading records…' : `${total.toLocaleString()} records`}</strong><span>{total ? `Page ${pageIndex + 1} of ${pageCount} · ${Math.min(pageIndex * PAGE_SIZE + 1, total)}–${Math.min((pageIndex + 1) * PAGE_SIZE, total)} shown` : `Page ${pageIndex + 1} · ${PAGE_SIZE} per page`}</span></div>
    {offline && <div className="offline-banner"><span className="status-dot" /><div><strong>Signal service is offline</strong><p>History could not be refreshed. Try again when the API is available.</p></div></div>}
    {loading && records === null ? <div className="panel"><LoadingState label="Loading signal history" /></div> : error ? <div className="panel"><ErrorState title={offline ? 'Signal history unavailable' : 'Could not load signal history'} detail={error instanceof Error ? error.message : 'The service could not be reached.'} onRetry={() => setRefreshKey((n) => n + 1)} /></div> : !records?.length ? <div className="panel"><EmptyState title="No signals match these filters" detail="Clear or adjust filters to browse stored records." /></div> : <div className="history-list" aria-live="polite">{records.map((signal) => <SignalHistoryCard key={signal.signal_id} signal={signal} />)}</div>}
    <nav className="pagination" aria-label="Signal history pages"><button className="button" disabled={pageIndex === 0 || loading} onClick={() => { setRecords(null); setTotal(0); setLoading(true); setPageIndex((n) => Math.max(0, n - 1)); }}>← Previous</button><span>{total ? `Page ${pageIndex + 1} of ${pageCount}` : 'No records'}</span><button className="button" disabled={loading || (pageIndex + 1) * PAGE_SIZE >= total} onClick={() => { setRecords(null); setTotal(0); setLoading(true); setPageIndex((n) => n + 1); }}>Next →</button></nav>
    <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Signal records are historical analysis. A displayed direction does not represent a current market quote or an instruction to trade.</p></div>
  </section>;
}
