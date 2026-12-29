import { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api/client';
import type { MarketCollectionItem, MarketCollectionResponse, ScannerAssetClass, ScannerItem, ScannerResponse } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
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

const COLLECTION_STATUS_LABELS: Record<string, string> = {
  available: 'Collecting', stale: 'Data stale', degraded: 'Degraded',
  unavailable: 'Unavailable', empty: 'No data yet',
};

const ITEM_STATUS_LABELS: Record<string, string> = {
  collected: 'Collected', partial: 'Partial', stale: 'Stale',
  failed: 'Failed', unavailable: 'Unavailable',
};

function itemTone(status: string) {
  if (status === 'collected') return 'tag tone-good';
  if (status === 'partial' || status === 'stale') return 'tag tone-warn';
  return 'tag tone-muted';
}

function formatMetric(value: number | null, options?: Intl.NumberFormatOptions) {
  if (value === null || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, options ?? { maximumSignificantDigits: 7 }).format(value);
}

function formatChange(value: number | null) {
  if (value === null || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
}

function CollectionRow({ item }: { item: MarketCollectionItem }) {
  return <tr>
    <td><strong>{item.symbol}</strong><small>{CLASS_LABELS[item.asset_class] ?? item.asset_class} · {item.provider}</small></td>
    <td><span className={itemTone(item.status)}>{ITEM_STATUS_LABELS[item.status] ?? item.status.replaceAll('_', ' ')}</span>
      {item.reason && <small>{item.reason.replaceAll('_', ' ')}</small>}
      {item.status !== 'collected' && !item.reason && <small>not counted as fresh collected data</small>}</td>
    <td>{formatMetric(item.price)}</td>
    <td>{formatChange(item.change_24h_percent)}</td>
    <td>{formatMetric(item.volume_24h, { notation: 'compact', maximumFractionDigits: 2 })}</td>
    <td>{item.volatility_percent === null ? '—' : `${item.volatility_percent.toFixed(2)}%`}</td>
    <td>{formatMetric(item.liquidity_usd, { style: 'currency', currency: 'USD', notation: 'compact', maximumFractionDigits: 2 })}</td>
    <td>{formatTimestamp(item.candles_as_of)}</td>
  </tr>;
}

function collectionTone(status: string) {
  if (status === 'available') return 'tag tone-good';
  if (status === 'stale' || status === 'degraded') return 'tag tone-warn';
  return 'tag tone-muted';
}

function CollectionCard({ data }: { data: MarketCollectionResponse }) {
  const cycle = data.latest_cycle;
  const status = data.status || 'empty';
  const instrumentLabel = data.coverage.instruments === 1 ? 'instrument' : 'instruments';
  const stale = data.is_stale || status === 'stale';
  return <div className="panel" aria-label="Market collection">
    <div className="panel-heading"><div><span className="eyebrow">MARKET COLLECTION</span>
      <h2>{data.coverage.instruments === 0
        ? 'No market data collected yet'
        : `${data.coverage.instruments} ${instrumentLabel} tracked`}</h2></div>
      <div className="collection-status">
        <span className={collectionTone(status)}>{COLLECTION_STATUS_LABELS[status] ?? status.replaceAll('_', ' ')}</span>
        <span className="count-chip">{formatTimestamp(cycle?.completed_at ?? data.checked_at)}</span>
      </div>
    </div>
    {data.coverage.instruments > 0 && <div className="scanner-coverage">
      {Object.entries(data.coverage.classes).map(([name, bucket]) => {
        const category = data.categories?.[name];
        return <div key={name} className="scan-summary" aria-label={`${CLASS_LABELS[name] ?? name} collection coverage`}>
          <div><small>{(CLASS_LABELS[name] ?? name).toUpperCase()}</small><strong>{bucket.instruments}</strong></div>
          {category && <div><small>HEALTH</small><strong>{category.status}</strong></div>}
          <div><small>COLLECTED</small><strong>{bucket.collected}</strong></div>
          <div><small>PARTIAL</small><strong>{bucket.partial}</strong></div>
          <div><small>STALE</small><strong>{bucket.stale}</strong></div>
          <div><small>FAILED</small><strong>{bucket.failed}</strong></div>
          <div><small>UNAVAILABLE</small><strong>{bucket.unavailable}</strong></div>
        </div>;
      })}
    </div>}
    {(data.coverage.historical_instruments ?? 0) > 0 && <p className="panel-footnote">
      Historical inactive rows not counted: {data.coverage.historical_instruments}.
    </p>}
    {data.status_detail && <p className="panel-footnote" role="status">
      {data.status_detail}
    </p>}
    {stale && <p className="panel-footnote" role="status">
      Market data is stale. The last completed candle timestamp is not fresh enough to count as collected data.
    </p>}
    {data.last_error_type && <p className="panel-footnote">
      Last collection error: {data.last_error_type}.
    </p>}
    {data.last_error_message && data.last_error_message !== data.last_error_type && <p className="panel-footnote">
      Latest collection message: {data.last_error_message}.
    </p>}
    {cycle && <p className="panel-footnote">
      Last cycle: {cycle.collected} collected from {cycle.attempted} attempted · unavailable: {cycle.unavailable} · failed: {cycle.failed} · skipped: {cycle.skipped}
      {cycle.error_type ? ` · error: ${cycle.error_type}` : ''}
      {cycle.universe_discovered > 0 ? ` · universe ${cycle.universe_supported}/${cycle.universe_discovered} supported` : ''}
    </p>}
    {data.items.length > 0 && <>
      <div className="table-scroll"><table className="admin-table" aria-label="Collected market metrics">
        <thead><tr>
          <th scope="col">Instrument</th><th scope="col">Status</th><th scope="col">Price</th>
          <th scope="col">24h change</th><th scope="col">24h volume</th>
          <th scope="col">Volatility</th><th scope="col">Est. liquidity</th>
          <th scope="col">Data as of</th>
        </tr></thead>
        <tbody>{data.items.map((item) => <CollectionRow key={`${item.market_type}:${item.symbol}`} item={item} />)}</tbody>
      </table></div>
      <p className="panel-footnote">Metrics come from completed scheduler candles. A dash means the provider does not report that value; it is never estimated. Stale, partial, failed and unavailable rows are not counted as fresh collected data.</p>
    </>}
    <p className="panel-footnote">{data.note}</p>
  </div>;
}

export function ScannerPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [state, setState] = useState<ScanState>({ status: 'loading' });
  const [collection, setCollection] = useState<MarketCollectionResponse | null>(null);
  const [collectionError, setCollectionError] = useState<string | null>(null);
  const [collectionLoading, setCollectionLoading] = useState(true);
  const [market, setMarket] = useState<ScannerAssetClass | 'all'>('all');
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    if (guest) { setState({ status: 'loading' }); return; }
    let active = true;
    setState({ status: 'loading' });
    api.scanner(market)
      .then((data) => { if (active) setState({ status: 'ready', data }); })
      .catch((error: unknown) => { if (active) setState({ status: 'error', error }); });
    const timer = window.setInterval(() => setRefresh((value) => value + 1), REFRESH_MS);
    return () => { active = false; window.clearInterval(timer); };
  }, [guest, market, refresh]);

  useEffect(() => {
    let active = true;
    if (typeof api.marketCollection !== 'function') {
      setCollectionLoading(false);
      return;
    }
    setCollectionLoading(true);
    api.marketCollection(market === 'all' ? undefined : market)
      .then((data) => {
        if (!active) return;
        setCollection(data);
        setCollectionError(null);
      })
      .catch((error: unknown) => {
        if (!active) return;
        setCollection(null);
        setCollectionError(error instanceof Error ? error.message : 'Market collection status is unavailable.');
      })
      .finally(() => { if (active) setCollectionLoading(false); });
    return () => { active = false; };
  }, [market, refresh]);

  const data = state.status === 'ready' ? state.data : null;
  const visible = useMemo(() => market === 'all' ? data?.items ?? []
    : (data?.items ?? []).filter((item) => item.asset_class === market), [data, market]);

  if (guest) return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">MULTI-MARKET SCANNER <span className="eyebrow-line" /></span>
        <h1>Scanner</h1>
        <p>Every instrument the scanner evaluated in its latest cycle, across crypto, forex and precious metals, with the entry condition that failed. Rows are analysis results, never trade instructions.</p></div>
    </div>
    {collectionLoading && !collection
      ? <div className="panel"><LoadingState label="Loading market collection" /></div>
      : collectionError ? <div className="panel"><ErrorState title="Market collection unavailable" detail={collectionError} /></div>
        : collection ? <CollectionCard data={collection} /> : null}
    <GuestLock title="Sign in or create an account to unlock scanner results."
      detail="Scanner coverage, per-instrument results, failed entry conditions and scan diagnostics are available to signed-in members with an active trial or subscription. Public market collection stays visible above." />
  </section>;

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

    {collectionLoading && !collection
      ? <div className="panel"><LoadingState label="Loading market collection" /></div>
      : collectionError
        ? <div className="panel"><ErrorState title="Market collection unavailable"
            detail={collectionError} onRetry={reload} /></div>
        : collection ? <CollectionCard data={collection} /> : null}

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

        {(data.scan.discovery_skipped ?? 0) > 0 && <p className="panel-footnote" role="status">
          {(data.scan.discovery_skipped ?? 0).toLocaleString()} of {(data.scan.discovered ?? data.scan.universe_size).toLocaleString()} discovered assets were skipped at discovery and never scanned, so they count as unavailable. The Reason column gives the skip reason for each row.
        </p>}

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
