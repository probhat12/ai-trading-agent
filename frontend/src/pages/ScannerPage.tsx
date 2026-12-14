import { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api/client';
import type { ScannerAssetClass, ScannerItem, ScannerResponse } from '../api/contracts';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

// The scanner only changes after a completed candle window, so poll gently.
const REFRESH_MS = 120_000;

const CLASS_LABELS: Record<string, string> = {
  crypto: 'Crypto', forex: 'Forex', metals: 'Precious metals',
};
const MARKETS: Array<ScannerAssetClass | 'all'> = ['all', 'crypto', 'forex', 'metals'];

const STATUS_LABELS: Record<string, string> = {
  generated: 'Actionable', rejected: 'Rejected', unavailable: 'Data unavailable',
  skipped: 'Insufficient history', failed: 'Scan failed', market_closed: 'Market closed',
  budget_denied: 'Provider budget', cooldown: 'Cooldown',
  quote_unavailable: 'No live quote', entry_invalidated: 'Entry invalidated',
};

function statusTone(status: string) {
  if (status === 'generated') return 'tag tone-good';
  if (status === 'rejected') return 'tag tone-warn';
  return 'tag tone-muted';
}

function statusLabel(status: string) {
  return STATUS_LABELS[status] ?? status.replaceAll('_', ' ');
}

function formatTimestamp(iso: string | null | undefined) {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return `${new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date)} UTC`;
}

type ScanState =
  | { status: 'loading' }
  | { status: 'ready'; data: ScannerResponse }
  | { status: 'error'; error: unknown };

function CoverageCard({ label, bucket }: {
  label: string;
  bucket: { instruments: number; actionable: number; rejected: number; not_published: number; unavailable: number };
}) {
  return <div className="panel">
    <div className="panel-heading"><div><span className="eyebrow">{label}</span>
      <h2>{bucket.instruments} instrument{bucket.instruments === 1 ? '' : 's'}</h2></div></div>
    <div className="scan-summary" aria-label={`${label} scan coverage`}>
      <div><small>ACTIONABLE</small><strong>{bucket.actionable}</strong></div>
      <div><small>REJECTED</small><strong>{bucket.rejected}</strong></div>
      <div><small>NOT PUBLISHED</small><strong>{bucket.not_published}</strong></div>
      <div><small>UNAVAILABLE</small><strong>{bucket.unavailable}</strong></div>
    </div>
  </div>;
}

function ScanRow({ item }: { item: ScannerItem }) {
  return <tr>
    <td><strong>{item.symbol}</strong><small>{CLASS_LABELS[item.asset_class] ?? item.asset_class}</small></td>
    <td><span className={statusTone(item.status)}>{statusLabel(item.status)}</span></td>
    <td>{item.direction ?? '—'}</td>
    <td>{item.failed_condition ? item.failed_condition.replaceAll('_', ' ') : '—'}</td>
    <td>{item.reason ?? '—'}</td>
  </tr>;
}

export function ScannerPage() {
  const [state, setState] = useState<ScanState>({ status: 'loading' });
  const [market, setMarket] = useState<ScannerAssetClass | 'all'>('all');
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setState({ status: 'loading' });
    api.scanner(market)
      .then((data) => { if (active) setState({ status: 'ready', data }); })
      .catch((error: unknown) => { if (active) setState({ status: 'error', error }); });
    const timer = window.setInterval(() => setRefresh((value) => value + 1), REFRESH_MS);
    return () => { active = false; window.clearInterval(timer); };
  }, [market, refresh]);

  const data = state.status === 'ready' ? state.data : null;
  const visible = useMemo(() => market === 'all' ? data?.items ?? []
    : (data?.items ?? []).filter((item) => item.asset_class === market), [data, market]);

  return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">MULTI-MARKET SCANNER <span className="eyebrow-line" /></span>
        <h1>Scanner</h1>
        <p>Every instrument the scanner evaluated in its latest cycle, across crypto, forex and precious metals, with the entry condition that failed. Rows are analysis results, never trade instructions.</p></div>
      <div className="heading-actions">
        <button className="button button-refresh" onClick={reload} disabled={state.status === 'loading'}>
          <span className={state.status === 'loading' ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh
        </button>
      </div>
    </div>

    <div className="panel signal-filters" aria-label="Scanner market filter">
      <label>MARKET
        <select value={market} onChange={(event) => setMarket(event.target.value as ScannerAssetClass | 'all')}>
          {MARKETS.map((value) => <option key={value} value={value}>
            {value === 'all' ? 'All markets' : CLASS_LABELS[value]}</option>)}
        </select>
      </label>
      <label>LAST COMPLETED SCAN
        <input readOnly value={formatTimestamp(data?.scan_completed_at)} />
      </label>
    </div>

    {state.status === 'loading' ? <div className="panel"><LoadingState label="Loading scanner results" /></div>
      : state.status === 'error' ? <div className="panel"><ErrorState
          title="Scanner results unavailable"
          detail={state.error instanceof Error ? state.error.message : 'The scan snapshot could not be loaded.'}
          onRetry={reload} /></div>
      : !data?.scan ? <div className="panel"><EmptyState title="No completed scan yet"
          detail="The scanner stores one row per instrument after each scheduler cycle. Enable the signal scheduler to populate it." /></div>
      : <>
        <div className="scanner-coverage">
          {Object.entries(data.coverage).map(([name, bucket]) =>
            <CoverageCard key={name} label={(CLASS_LABELS[name] ?? name).toUpperCase()} bucket={bucket} />)}
        </div>

        {!data.scheduler_configured && <div className="offline-banner"><span className="status-dot" />
          <div><strong>Signal scheduler is not configured</strong><p>Rows below are from the last stored cycle and will not refresh until the scheduler runs.</p></div></div>}

        {visible.length ? <div className="panel">
          <div className="panel-heading"><div><span className="eyebrow">LATEST CYCLE</span>
            <h2>{visible.length} instrument{visible.length === 1 ? '' : 's'}</h2></div>
            <span className="count-chip">{formatTimestamp(data.scan_completed_at)}</span></div>
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">Instrument</th><th scope="col">Result</th>
              <th scope="col">Direction</th><th scope="col">Failed condition</th><th scope="col">Reason</th></tr></thead>
            <tbody>{visible.map((item) => <ScanRow key={`${item.market_type}:${item.symbol}`} item={item} />)}</tbody>
          </table></div>
          {data.truncated && <p className="panel-footnote">Showing the first {visible.length} of {data.scan.attempted ?? visible.length} scanned rows.</p>}
        </div> : <div className="panel"><EmptyState title="No instruments in this market"
          detail="This market has no rows in the latest cycle. Forex is skipped while the weekly session is closed." /></div>}

        <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span>
          <p>{data.note} A rejected row means an entry condition failed, not that the market is bearish or bullish.</p></div>
      </>}
  </section>;
}
