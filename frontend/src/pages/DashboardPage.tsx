import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, ApiError } from '../api/client';
import type { Instrument, MarketMover, MarketMovers, MarketSnapshot, MarketStatusItem, NewsStatus, OperationalHealth, Quote, SignalRecord } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';
import { InstrumentSearch } from '../components/InstrumentSearch';
import { InstrumentWatchlist, type WatchlistResolution } from '../components/InstrumentWatchlist';
import { StatusStrip } from '../components/StatusStrip';
import { LivePredictionSummary } from '../components/LivePredictionSummary';
import { useInstrumentWatchlist } from '../hooks/useInstrumentWatchlist';

interface DashboardData {
  instruments: Instrument[] | null;
  crypto: Instrument[] | null;
  snapshots: MarketSnapshot[] | null;
  signals: SignalRecord[] | null;
  signalsTotal: number | null;
  market: MarketStatusItem[] | null;
  news: NewsStatus | null;
  health: OperationalHealth | null;
  quotes: Quote[] | null;
  movers: MarketMovers | null;
  errors: Partial<Record<'instruments' | 'crypto' | 'signals' | 'market' | 'news' | 'health' | 'snapshots' | 'quotes' | 'movers', string>>;
  apiAvailable: boolean | null;
}

const DASHBOARD_QUOTE_SYMBOLS = ['BTC/USDT', 'ETH/USDT', 'EUR/USD', 'GBP/USD', 'XAUT/USDT', 'XAG/USD'];
const METAL_BASES = new Set(['XAG', 'XAU', 'XAUT', 'XPT', 'XPD']);
const SIGNAL_SCOPES = ['all', 'crypto', 'metals'] as const;

const initialData: DashboardData = {
  instruments: null, crypto: null, snapshots: null, signals: null, signalsTotal: null, market: null, news: null, health: null, quotes: null, movers: null, errors: {}, apiAvailable: null,
};

const REFRESH_INTERVAL_MS = 60_000;
// A snapshot older than three refresh cycles is presented as stale rather than current.
const STALE_AFTER_MS = REFRESH_INTERVAL_MS * 3;

function timestampValue(value: string | null | undefined) {
  const parsed = value ? Date.parse(value) : Number.NaN;
  return Number.isNaN(parsed) ? 0 : parsed;
}

function newestFirst(left: SignalRecord, right: SignalRecord) {
  // Trust the recorded creation time, not the array order a response arrived in.
  return timestampValue(right.created_at) - timestampValue(left.created_at)
    || timestampValue(right.generated_at) - timestampValue(left.generated_at);
}

function signalCategory(signal: SignalRecord) {
  return METAL_BASES.has(signal.symbol.split('/')[0]?.toUpperCase() ?? '') ? 'metals' : 'crypto';
}

function errorMessage(error: unknown) {
  return error instanceof ApiError ? error.message : 'The service could not be reached.';
}

function formatDate(value: string | null | undefined) {
  if (!value) return 'Timestamp unavailable';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Timestamp unavailable' : new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date) + ' UTC';
}

function formatPrice(value: number | null) {
  if (value === null || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function formatPercent(value: number | null) {
  if (value === null || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
}

function ageLabel(seconds: number | null) {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return 'Age unavailable';
  if (seconds < 60) return `${Math.floor(seconds)}s old`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m old`;
  return `${(seconds / 3600).toFixed(1)}h old`;
}

function statusTone(value: string) {
  if (['available', 'supported', 'live', 'active', 'running', 'target_reached'].includes(value)) return 'tone-good';
  if (['stale', 'degraded', 'indicative', 'discoverable'].includes(value)) return 'tone-warn';
  if (['LONG'].includes(value)) return 'tone-long';
  if (['SHORT'].includes(value)) return 'tone-short';
  return 'tone-muted';
}

function SignalCard({ signal }: { signal: SignalRecord }) {
  return <article className="signal-row">
    <div className={`decision-mark decision-${signal.direction.toLowerCase()}`} aria-label={`Direction ${signal.direction}`}>{signal.direction === 'WAIT' ? '—' : signal.direction === 'LONG' ? '↗' : '↘'}</div>
    <div className="signal-main">
      <div className="signal-name"><strong>{signal.symbol}</strong><span className={`tag ${statusTone(signal.direction)}`}>{signal.direction}</span></div>
      <div className="signal-meta">{signal.market_type.toUpperCase()} <span>·</span> {signal.timeframe} <span>·</span> {formatDate(signal.generated_at)}</div>
    </div>
    <span className={`tag lifecycle-tag ${statusTone(signal.status)}`}>{signal.status.replaceAll('_', ' ')}</span>
    <div className="signal-levels">
      {signal.direction === 'WAIT' ? <span className="levels-empty">No entry plan</span> : <>
        <span><small>ENTRY</small>{signal.entry_low === null || signal.entry_high === null ? '—' : `${formatPrice(signal.entry_low)} – ${formatPrice(signal.entry_high)}`}</span>
        <span><small>STOP</small>{formatPrice(signal.stop_loss)}</span>
        <span><small>TARGET 1</small>{formatPrice(signal.target1)}</span>
        <span><small>R:R</small>{signal.reward_risk === null ? '—' : `${signal.reward_risk.toFixed(2)}R`}</span>
      </>}
    </div>
  </article>;
}

function DashboardSkeleton() {
  return <div className="dashboard-grid" aria-label="Dashboard loading"><div className="skeleton skeleton-wide" /><div className="skeleton" /><div className="skeleton" /><div className="skeleton skeleton-panel" /><div className="skeleton skeleton-panel" /></div>;
}

async function resolveWatchlistId(instrumentId: string, signal: AbortSignal): Promise<WatchlistResolution> {
  const rawId = instrumentId.startsWith('coingecko:') ? instrumentId.slice('coingecko:'.length) : '';
  const [coinId, pairKey] = rawId.split('|');
  if (!coinId) return { status: 'unsupported', message: 'Only canonical CoinGecko IDs with an exact pair can be watched.' };
  try {
    if (pairKey) {
      const listings = await api.cryptoListings(coinId, { signal });
      const selected = listings.find((item) => item.provider_symbol === pairKey.replace('-', '/'));
      return selected
        ? { status: 'supported', instrument: { ...selected, instrument_id: instrumentId }, listings }
        : { status: 'unsupported', listings, message: `The saved pair ${pairKey.replace('-', '/')} is no longer verified as a Binance Spot listing.` };
    }
    const instrument = await api.cryptoResolution(coinId, { signal });
    return { status: 'unsupported', instrument, message: 'A saved item must include an exact verified Binance pair.' };
  } catch (error) {
    if (signal.aborted) return { status: 'error', message: 'Resolution request was superseded.' };
    return { status: 'error', message: error instanceof Error ? error.message : 'Binance Spot support could not be resolved.' };
  }
}

export function DashboardPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [data, setData] = useState(initialData);
  const [loading, setLoading] = useState(true);
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const loadVersion = useRef(0);
  const inFlight = useRef(false);
  const watchlist = useInstrumentWatchlist();
  const [watchlistResolutions, setWatchlistResolutions] = useState<Record<string, WatchlistResolution>>({});
  const [watchlistSnapshots, setWatchlistSnapshots] = useState<Record<string, MarketSnapshot>>({});
  const [watchlistLoading, setWatchlistLoading] = useState(false);
  const [watchlistSnapshotError, setWatchlistSnapshotError] = useState<string | null>(null);
  const [watchlistReloadToken, setWatchlistReloadToken] = useState(0);
  const [signalScope, setSignalScope] = useState<(typeof SIGNAL_SCOPES)[number]>('all');
  const [moverView, setMoverView] = useState<'gainers' | 'losers'>('gainers');

  const load = useCallback(async ({ background = false }: { background?: boolean } = {}) => {
    if (background && inFlight.current) return;
    const version = ++loadVersion.current;
    inFlight.current = true;
    if (!background) setLoading(true);
    const results = await Promise.allSettled(guest ? [
      api.instruments(), api.cryptoTop(8),
      api.marketQuotes(DASHBOARD_QUOTE_SYMBOLS, 'auto'), api.marketMovers(5),
    ] as const : [
      api.instruments(), api.cryptoTop(8), api.latestSignals(50), api.marketStatus(), api.newsStatus(), api.operationalHealth(),
      api.marketQuotes(DASHBOARD_QUOTE_SYMBOLS, 'auto'), api.marketMovers(5),
    ] as const);
    const next: DashboardData = { ...initialData, errors: {} };
    const keyNames = guest
      ? ['instruments', 'crypto', 'quotes', 'movers'] as const
      : ['instruments', 'crypto', 'signals', 'market', 'news', 'health', 'quotes', 'movers'] as const;
    results.forEach((result, index) => {
      const key = keyNames[index];
      if (result.status === 'fulfilled') {
        if (key === 'instruments') next.instruments = result.value as Instrument[];
        if (key === 'crypto') next.crypto = result.value as Instrument[];
        if (key === 'signals') {
          const page = result.value as { items: SignalRecord[]; total: number };
          next.signals = [...page.items].sort(newestFirst);
          next.signalsTotal = page.total;
        }
        if (key === 'market') next.market = (result.value as { items: MarketStatusItem[] }).items;
        if (key === 'news') next.news = result.value as NewsStatus;
        if (key === 'health') next.health = result.value as OperationalHealth;
        if (key === 'quotes') next.quotes = (result.value as { items: Quote[] }).items;
        if (key === 'movers') next.movers = result.value as MarketMovers;
      } else next.errors[key as keyof typeof next.errors] = errorMessage(result.reason);
    });
    const fulfilled = results.filter((result) => result.status === 'fulfilled').length;
    next.apiAvailable = fulfilled > 0 ? true : false;
    if (version !== loadVersion.current) { inFlight.current = false; return; }
    setData(next);
    // Never advance the "Updated" clock on a refresh where nothing answered.
    if (fulfilled > 0) setLastUpdated(new Date().toISOString());
    setLoading(false);
    inFlight.current = false;
    if (next.crypto?.length) {
      try {
        const snapshots = await api.marketSnapshots(next.crypto.slice(0, 6).map((instrument) => instrument.instrument_id));
        if (version === loadVersion.current) setData((current) => ({ ...current, snapshots }));
      } catch (reason) {
        if (version === loadVersion.current) setData((current) => ({ ...current, errors: { ...current.errors, snapshots: errorMessage(reason) } }));
      }
    }
  }, [guest]);

  const refreshDashboard = useCallback(async () => {
    setWatchlistReloadToken((current) => current + 1);
    await load();
  }, [load]);

  useEffect(() => { void load(); }, [load]);

  // Without this the panel only ever shows the snapshot from the moment the tab
  // was opened, so newly published signals never appear until a manual reload.
  useEffect(() => {
    const refreshQuietly = () => { if (document.visibilityState !== 'hidden') void load({ background: true }); };
    const timer = window.setInterval(refreshQuietly, REFRESH_INTERVAL_MS);
    const onVisibilityChange = () => { if (document.visibilityState === 'visible') refreshQuietly(); };
    window.addEventListener('focus', refreshQuietly);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener('focus', refreshQuietly);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [load]);

  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const ids = watchlist.ids;
    setWatchlistSnapshotError(null);
    if (!ids.length) {
      setWatchlistResolutions({});
      setWatchlistSnapshots({});
      setWatchlistLoading(false);
      return () => controller.abort();
    }
    setWatchlistLoading(true);
    setWatchlistSnapshots({});
    setWatchlistResolutions(Object.fromEntries(ids.map((id) => [id, { status: 'resolving' as const }])));
    void (async () => {
      const resolved = await Promise.all(ids.map(async (id) => [id, await resolveWatchlistId(id, controller.signal)] as const));
      if (!active) return;
      const resolutionMap = Object.fromEntries(resolved);
      setWatchlistResolutions(resolutionMap);
      const supportedIds = ids.filter((id) => resolutionMap[id]?.status === 'supported');
      if (!supportedIds.length) {
        setWatchlistSnapshots({});
        setWatchlistLoading(false);
        return;
      }
      try {
        const snapshots = await api.marketSnapshots(supportedIds, { signal: controller.signal });
        if (active) setWatchlistSnapshots(Object.fromEntries(snapshots.map((snapshot) => [snapshot.instrument_id, snapshot])));
      } catch (error) {
        if (active && !controller.signal.aborted) setWatchlistSnapshotError(error instanceof Error ? error.message : 'Binance snapshots are unavailable.');
      } finally {
        if (active) setWatchlistLoading(false);
      }
    })();
    return () => { active = false; controller.abort(); };
  }, [watchlist.ids, watchlistReloadToken]);

  const marketCounts = useMemo(() => {
    if (!data.market) return null;
    return data.market.reduce((counts, item) => {
      if (item.availability === 'available') counts.available += 1;
      else if (item.availability === 'stale') counts.stale += 1;
      else counts.unavailable += 1;
      return counts;
    }, { available: 0, stale: 0, unavailable: 0 });
  }, [data.market]);

  const discoveryCounts = useMemo(() => {
    if (!data.instruments) return null;
    return data.instruments.reduce((counts, item) => {
      counts[item.asset_class] = (counts[item.asset_class] ?? 0) + 1;
      return counts;
    }, {} as Record<string, number>);
  }, [data.instruments]);

  const latestMarket = useMemo(() => {
    const bySymbol = new Map<string, MarketStatusItem>();
    for (const item of data.market ?? []) {
      const previous = bySymbol.get(item.symbol);
      if (!previous || item.updated_at > previous.updated_at) bySymbol.set(item.symbol, item);
    }
    return bySymbol;
  }, [data.market]);

  const snapshotsById = useMemo(() => new Map((data.snapshots ?? []).map((snapshot) => [snapshot.instrument_id, snapshot])), [data.snapshots]);
  const scopedSignals = useMemo(() => (data.signals ?? [])
    .filter((signal) => signalScope === 'all' || signalCategory(signal) === signalScope)
    .slice(0, 8), [data.signals, signalScope]);
  const scan = data.health?.jobs.signals.last_scan ?? null;
  const scanCounts = scan ? {
    scanned: scan.assets_scanned ?? scan.successfully_scanned,
    actionable: scan.actionable ?? scan.generated,
    rejected: scan.rejected_candidates ?? scan.rejected ?? 0,
    unavailable: scan.unavailable_assets ?? (scan.failed + scan.skipped + scan.market_closed + scan.budget_denied),
  } : null;
  const moverItems = data.movers ? (moverView === 'gainers' ? data.movers.gainers : data.movers.losers) : [];
  const predictionHealth = data.health?.jobs.predictions ?? null;
  const collectionHealth = data.health?.jobs.market_collection ?? null;
  const predictionError = predictionHealth?.last_refresh?.last_error_type
    ?? predictionHealth?.last_refresh?.error
    ?? predictionHealth?.last_horizon_refresh?.last_error_type
    ?? predictionHealth?.last_horizon_refresh?.error ?? null;

  if (loading && !data.apiAvailable) return <section className="page-content"><PageHeading lastUpdated={lastUpdated} onRefresh={refreshDashboard} loading={loading} stale={false} /><LoadingState label="Connecting to market services" /><DashboardSkeleton /></section>;

  const allFailed = data.apiAvailable === false;
  const isStale = lastUpdated !== null && Date.now() - timestampValue(lastUpdated) > STALE_AFTER_MS;
  return <section className="page-content">
    <PageHeading lastUpdated={lastUpdated} onRefresh={refreshDashboard} loading={loading} stale={isStale} />
    {allFailed && <div className="offline-banner"><span className="status-dot" /><div><strong>Dashboard is offline</strong><p>Could not reach the API. Cached browser data is not being presented as current.</p></div><button className="button button-subtle" onClick={() => void refreshDashboard()}>Retry</button></div>}
    <StatusStrip apiAvailable={data.apiAvailable} market={marketCounts} news={data.news} newsError={Boolean(data.errors.news)} guest={guest} />
    <div className="metric-grid">
      <MetricCard label="ACTIONABLE SIGNALS" value={scanCounts ? String(scanCounts.actionable).padStart(2, '0') : data.signals ? String(data.signals.length).padStart(2, '0') : '—'} detail={guest ? 'Sign in to view live signals' : scanCounts ? `${scanCounts.scanned} assets scanned · ${scanCounts.rejected} rejected · ${scanCounts.unavailable} unavailable` : data.signals ? 'Qualified BUY and SELL setups' : 'Signal service unavailable'} icon="↗" tone="violet" error={guest ? undefined : data.errors.signals} onRetry={refreshDashboard} />
      <MetricCard label="INSTRUMENTS FOUND" value={data.instruments ? String(data.instruments.length).padStart(2, '0') : '—'} detail={discoveryCounts ? `${discoveryCounts.crypto ?? 0} crypto · ${discoveryCounts.forex ?? 0} forex references` : 'Catalogue unavailable'} icon="◈" tone="blue" error={data.errors.instruments} onRetry={refreshDashboard} />
      <MetricCard label="MARKET SERIES" value={marketCounts ? String(marketCounts.available).padStart(2, '0') : '—'} detail={guest ? 'Sign in for premium market status' : marketCounts ? `${marketCounts.stale} stale · ${marketCounts.unavailable} unavailable` : 'No market status recorded'} icon="⌁" tone="mint" error={guest ? undefined : data.errors.market} onRetry={refreshDashboard} />
      <MetricCard label="NEWS INTELLIGENCE" value={data.news ? data.news.enabled ? data.news.availability.toUpperCase() : 'OFF' : '—'} detail={guest ? 'Sign in to read news intelligence' : data.news ? `${data.news.cached_item_count} cached headlines` : 'Provider status unavailable'} icon="◉" tone="amber" error={guest ? undefined : data.errors.news} onRetry={refreshDashboard} />
    </div>
    {guest ? <section className="panel"><GuestLock compact title="Sign in or create an account to unlock market predictions." detail="Live prediction summaries and horizon direction are available to signed-in members with an active trial or subscription." /></section> : <LivePredictionSummary />}
    <div className="dashboard-grid">
      <section className="panel signal-panel">
        <div className="panel-heading"><div><span className="eyebrow">SIGNAL FEED · ACTIONABLE ONLY</span><h2>Latest signals</h2></div><span className="count-chip">{guest ? 'Members' : data.signals ? (data.signalsTotal !== null && data.signalsTotal > data.signals.length ? `${data.signals.length} of ${data.signalsTotal} shown` : `${data.signals.length} shown`) : '—'}</span></div>
        {!guest && scanCounts && <div className="scan-summary" aria-label="Latest scan coverage">
          <div><small>TOTAL SCANNED</small><strong>{scanCounts.scanned}</strong></div>
          <div><small>ACTIONABLE</small><strong>{scanCounts.actionable}</strong></div>
          <div><small>REJECTED</small><strong>{scanCounts.rejected}</strong></div>
          <div><small>UNAVAILABLE</small><strong>{scanCounts.unavailable}</strong></div>
        </div>}
        {!guest && <div className="scope-filters" role="group" aria-label="Signal asset filter">
          {SIGNAL_SCOPES.map((scope) => <button key={scope} type="button"
            className={`scope-chip ${signalScope === scope ? 'is-active' : ''}`}
            aria-pressed={signalScope === scope} onClick={() => setSignalScope(scope)}>
            {scope === 'all' ? 'All assets' : scope === 'crypto' ? 'Crypto' : 'Metals'}
          </button>)}
        </div>}
        {guest ? <GuestLock compact title="Sign in or create an account to access live signals." detail="Live entries, stops, targets and scan coverage are visible only to signed-in members with an active trial or subscription." />
          : data.errors.signals ? <ErrorState detail={data.errors.signals} onRetry={() => void refreshDashboard()} /> : data.signals?.length ? (scopedSignals.length ? <div className="signal-list">{scopedSignals.map((signal) => <SignalCard key={signal.signal_id} signal={signal} />)}</div> : <EmptyState title="No signals in this filter" detail="No actionable setups match this asset scope right now." />) : <EmptyState title="No actionable signals right now. Market conditions do not meet entry criteria." detail="Qualified BUY and SELL setups with a complete risk plan will appear here." />}
        {!guest && <p className="panel-footnote">{scan
          ? `Last scan ${formatDate(scan.completed_at)} · ${scan.successfully_scanned}/${scan.universe_size} assets successfully scanned${scan.failed ? ` · ${scan.failed} failed` : ''}${scan.universe_stale ? ' · universe snapshot stale' : ''}.`
          : 'Scan coverage appears after the signal scheduler completes a cycle.'}</p>}
      </section>
      <section className="panel movers-panel">
        <div className="panel-heading"><div><span className="eyebrow">MARKET MOVERS · NOT TRADE SIGNALS</span><h2>{moverView === 'gainers' ? 'Top 5 gainers' : 'Top 5 losers'}</h2></div><span className={`tag ${data.movers?.stale ? 'tone-warn' : 'tone-muted'}`}>{data.movers ? `${data.movers.supported_count}/${data.movers.universe_size} mapped` : '—'}</span></div>
        <div className="scope-filters" role="group" aria-label="Mover filter">
          <button type="button" className={`scope-chip ${moverView === 'gainers' ? 'is-active' : ''}`} aria-pressed={moverView === 'gainers'} onClick={() => setMoverView('gainers')}>Winners</button>
          <button type="button" className={`scope-chip ${moverView === 'losers' ? 'is-active' : ''}`} aria-pressed={moverView === 'losers'} onClick={() => setMoverView('losers')}>Losers</button>
        </div>
        {data.errors.movers ? <ErrorState detail={data.errors.movers} onRetry={() => void refreshDashboard()} /> : moverItems.length ? <div className="mover-list">{moverItems.map((mover: MarketMover) => <div className="mover-row" key={mover.wire_symbol}>
          <span className="mover-rank">#{mover.rank ?? '—'}</span>
          <div className="mover-main"><strong>{mover.symbol}</strong><span>{mover.name}</span></div>
          <div className="mover-price"><strong>{formatPrice(mover.price)}</strong><span className={(mover.change_24h_percent ?? 0) >= 0 ? 'quote-up' : 'quote-down'}>{formatPercent(mover.change_24h_percent)}</span></div>
        </div>)}</div> : <EmptyState title="No movers available" detail="The ranked universe has no 24-hour movement data right now." />}
        <p className="panel-footnote">{data.movers?.error ? `Universe refresh issue: ${data.movers.error}. ` : ''}24-hour movement from CoinGecko ranking data; these are market movers, not trade signals.</p>
      </section>
      <section className="panel discovery-panel">
        <div className="panel-heading"><div><span className="eyebrow">REFERENCE CATALOGUE</span><h2>Crypto discovery</h2></div><span className="provider-chip">COINGECKO</span></div>
        {data.errors.crypto ? <ErrorState detail={data.errors.crypto} onRetry={() => void refreshDashboard()} /> : data.crypto?.length ? <div className="instrument-list">{data.crypto.slice(0, 6).map((instrument) => {
          const market = latestMarket.get(instrument.provider_symbol ?? instrument.symbol);
          const snapshot = snapshotsById.get(instrument.instrument_id);
          return <div className="instrument-row" key={instrument.instrument_id}>
            <div className="asset-avatar">{instrument.symbol.slice(0, 1)}</div>
            <div className="instrument-main"><strong>{instrument.name}</strong><span>{instrument.symbol} <i>·</i> {instrument.availability.replaceAll('_', ' ')}</span></div>
            <div className="instrument-data instrument-data-stacked">
              <div className="reference-quote"><small>COINGECKO · INDICATIVE</small><strong>{instrument.current_price !== null && instrument.data_status === 'indicative' ? formatPrice(instrument.current_price) : 'Unavailable'}</strong><span className="instrument-time">{instrument.current_price !== null ? formatDate(instrument.freshness_at ?? instrument.last_reference_refresh) : instrument.availability}</span></div>
              <div className="live-quote"><small>BINANCE SPOT · {snapshot?.exchange_symbol ?? (snapshot ? 'PAIR UNRESOLVED' : data.errors.snapshots ? 'SNAPSHOT UNAVAILABLE' : 'LOADING')}</small>{snapshot?.last_price !== null && snapshot?.last_price !== undefined ? <><strong>{formatPrice(snapshot.last_price)} <span className={`tag snapshot-status snapshot-${snapshot.status}`}>{snapshot.status === 'stale' ? 'STALE CACHE' : snapshot.status.toUpperCase()}</span></strong><span className="snapshot-movement">24h {formatPercent(snapshot.price_change_percent_24h)}{snapshot.price_change_24h === null ? '' : ` · ${formatPrice(snapshot.price_change_24h)}`}</span><span className="instrument-time">{ageLabel(snapshot.freshness_seconds)} · fetched {formatDate(snapshot.fetched_at)}</span></> : <><strong className="value-muted">{snapshot?.status === 'ambiguous' ? 'Pair selection ambiguous' : snapshot?.status === 'unsupported' ? 'Spot pair unsupported' : data.errors.snapshots ? 'Live snapshot unavailable' : 'Loading live snapshot…'}</strong><span className="instrument-time">{snapshot?.reason ?? data.errors.snapshots ?? (market ? `${market.availability} candle status` : 'Awaiting snapshot')}</span></>}</div>
            </div>
          </div>;
        })}</div> : <EmptyState title="Catalogue unavailable" detail="No instrument discovery data is available right now." />}
        {data.errors.snapshots && <p className="panel-footnote snapshot-error">Live Binance snapshots unavailable: {data.errors.snapshots}</p>}
        <p className="panel-footnote">CoinGecko values are indicative discovery references. Binance Spot snapshots are separately labeled with their freshness status and timestamps.</p>
      </section>
      <section className="panel instrument-tools-panel">
        <div className="panel-heading"><div><span className="eyebrow">PERSONAL INSTRUMENTS</span><h2>Search and watch</h2></div><span className="count-chip">{watchlist.ids.length}/{watchlist.limit}</span></div>
        <InstrumentSearch watchedIds={watchlist.ids} onAdd={watchlist.add} />
        <div className="instrument-tools-divider" />
        <InstrumentWatchlist ids={watchlist.ids} resolutions={watchlistResolutions} snapshots={watchlistSnapshots}
          loading={watchlistLoading} snapshotError={watchlistSnapshotError} storageNotice={watchlist.notice} onRemove={watchlist.remove} />
      </section>
      <section className="panel quote-panel">
        <div className="panel-heading"><div><span className="eyebrow">UNIFIED QUOTES</span><h2>Live market quotes</h2></div><span className="provider-chip">BINANCE · TWELVE DATA</span></div>
        {data.errors.quotes ? <ErrorState detail={data.errors.quotes} onRetry={() => void refreshDashboard()} /> : data.quotes?.length ? <div className="quote-list">{data.quotes.map((quote) => <div className="quote-row" key={`${quote.market}-${quote.symbol}`}>
          <div className="quote-main"><strong>{quote.symbol}</strong><span>{quote.market.toUpperCase()} · {quote.source.replaceAll('_', ' ')}</span></div>
          <div className="quote-price"><strong>{formatPrice(quote.price)}</strong><span className={(quote.change_pct ?? 0) >= 0 ? 'quote-up' : 'quote-down'}>{formatPercent(quote.change_pct)}</span></div>
          <span className={`tag ${quote.status === 'live' ? 'tone-good' : quote.status === 'stale' ? 'tone-warn' : 'tone-muted'}`}>{quote.status}</span>
          <small className="quote-time">{quote.reason ?? formatDate(quote.received_at)}</small>
        </div>)}</div> : <EmptyState title="No quotes available" detail="The quote service returned no items for the dashboard instruments." />}
        <p className="panel-footnote">Provider values are labeled live, stale, or unavailable with their source and receipt time. Missing prices and bid/ask values are never inferred.</p>
      </section>
      <section className="panel market-panel">
        <div className="panel-heading"><div><span className="eyebrow">DATA QUALITY</span><h2>Market availability</h2></div><span className="panel-icon">⌁</span></div>
        {guest ? <GuestLock compact title="Sign in or create an account to view market availability." detail="Premium market status and candle coverage appear after sign in. Public quotes and charts stay open." /> : data.errors.market ? <ErrorState detail={data.errors.market} onRetry={() => void refreshDashboard()} /> : data.market?.length ? <div className="market-table-wrap"><table className="market-table"><thead><tr><th>SYMBOL</th><th>FRAME</th><th>STATUS</th><th>AS OF</th></tr></thead><tbody>{data.market.slice(0, 6).map((item) => <tr key={`${item.source}-${item.symbol}-${item.timeframe}`}><td><strong>{item.symbol}</strong><small>{item.source}</small></td><td>{item.timeframe}</td><td><span className={`tag ${statusTone(item.availability)}`}>{item.availability}</span></td><td><strong>{item.as_of ? ageLabel(item.freshness_seconds) : '—'}</strong><small>{formatDate(item.as_of)}</small></td></tr>)}</tbody></table></div> : <EmptyState title="No market status recorded" detail="Status appears after the signal scheduler checks completed market candles." />}
      </section>
      <section className="panel provider-panel">
        <div className="panel-heading"><div><span className="eyebrow">PROVIDER HEALTH</span><h2>News intelligence</h2></div><span className={`tag ${statusTone(data.news?.availability ?? 'unavailable')}`}>{data.news?.is_stale ? 'stale' : data.news?.enabled ? data.news.availability : 'disabled'}</span></div>
        {guest ? <GuestLock compact title="Sign in or create an account to read news intelligence." detail="Headlines, source links and risk labels are available to signed-in members with an active trial or subscription." /> : data.errors.news ? <ErrorState detail={data.errors.news} onRetry={() => void refreshDashboard()} /> : data.news ? <div className="provider-content"><div className="provider-stat"><strong>{data.news.cached_item_count}</strong><span>cached items</span></div><div className="provider-detail"><span>Last successful collection</span><strong>{formatDate(data.news.last_success_at)}</strong>{data.news.result_age_seconds !== null && <small>{ageLabel(data.news.result_age_seconds)}</small>}{data.news.is_stale && <small className="tone-short-text">Collection is stale or has not succeeded yet.</small>}</div>{data.news.last_error_type && <div className="warning-note"><span>!</span><p>Latest collection reported <strong>{data.news.last_error_type}</strong>. Previously collected items remain available.</p></div>}</div> : <EmptyState title="Provider status unavailable" detail="The API did not return news health information." />}
      </section>
      <section className="panel operational-panel">
        <div className="panel-heading"><div><span className="eyebrow">INTEGRATION MONITORING</span><h2>Application and provider health</h2></div><span className={`tag ${statusTone(data.health?.backend.status ?? 'unavailable')}`}>{data.health?.backend.status ?? 'unknown'}</span></div>
        {guest ? <GuestLock compact title="Sign in or create an account to view provider health." detail="Operational monitoring and integration health are available to signed-in members." /> : data.errors.health ? <ErrorState detail={data.errors.health} onRetry={() => void refreshDashboard()} /> : data.health ? <div className="operational-grid">
          <div><strong>Signal scheduler</strong><span className={`tag ${statusTone(data.health.jobs.signals.availability)}`}>{data.health.jobs.signals.availability}</span><small>Last complete cycle: {formatDate(data.health.jobs.signals.last_success_at)}</small><small>Latest stored signal: {formatDate(data.health.jobs.signals.last_signal_generation_at)}</small>{data.health.jobs.signals.failed_instrument_count > 0 && <small className="tone-short-text">{data.health.jobs.signals.failed_instrument_count} instrument update failures observed</small>}{data.health.jobs.signals.last_error_type && <small className="tone-short-text">Latest scheduler error: {data.health.jobs.signals.last_error_type}</small>}</div>
          {predictionHealth && <div><strong>Predictions</strong><span className={`tag ${statusTone(predictionHealth.availability)}`}>{predictionHealth.availability}</span><small>{predictionHealth.stored} 15m rows · {predictionHealth.horizon_stored} horizon rows</small><small>Last refresh: {formatDate(predictionHealth.last_refresh?.checked_at)}</small>{predictionError && <small className="tone-short-text">Latest prediction error: {predictionError}</small>}</div>}
          {collectionHealth && <div><strong>Market collection</strong><span className={`tag ${statusTone(collectionHealth.is_stale ? 'stale' : collectionHealth.status)}`}>{collectionHealth.is_stale ? 'stale' : collectionHealth.status}</span><small>{collectionHealth.collected_count} collected · {collectionHealth.failed_count} failed · {collectionHealth.stale_count} stale · {collectionHealth.unavailable_count} unavailable</small><small>Last attempt: {formatDate(collectionHealth.last_attempt_at)}</small>{collectionHealth.is_stale && <small className="tone-short-text">Collected market data is stale.</small>}{collectionHealth.status_detail && <small className="tone-short-text">{collectionHealth.status_detail}</small>}{collectionHealth.last_error_type && <small className="tone-short-text">Latest collection error: {collectionHealth.last_error_type}</small>}</div>}
          <div><strong>News · GDELT</strong><span className={`tag ${statusTone(data.health.jobs.news.is_stale ? 'stale' : data.health.jobs.news.availability)}`}>{data.health.jobs.news.is_stale ? 'stale' : data.health.jobs.news.availability}</span><small>Last success: {formatDate(data.health.jobs.news.last_success_at)}</small>{data.health.jobs.news.last_error_type && <small className="tone-short-text">Latest provider error: {data.health.jobs.news.last_error_type}</small>}</div>
          {data.health.jobs.whales.exchanges.map((exchange) => <div key={exchange.exchange}><strong>{exchange.exchange === 'hyperliquid' ? 'Hyperliquid' : 'Lighter'}</strong><span className={`tag ${statusTone(exchange.is_stale ? 'stale' : exchange.availability)}`}>{exchange.is_stale ? 'stale' : exchange.availability}</span><small>Last success: {formatDate(exchange.last_success_at)}</small>{exchange.last_error_type && <small className="tone-short-text">Latest provider error: {exchange.last_error_type}</small>}{exchange.exchange === 'hyperliquid' && data.health?.jobs.whales.hyperliquid_stream_status && <small>Public trade stream: {data.health?.jobs.whales.hyperliquid_stream_status}</small>}</div>)}
          <div><strong>Binance snapshots</strong><span className={`tag ${statusTone(data.health.jobs.market_snapshots.status)}`}>{data.health.jobs.market_snapshots.status.replaceAll('_', ' ')}</span><small>On-demand · last success: {formatDate(data.health.jobs.market_snapshots.last_success_at)}</small>{data.health.jobs.market_snapshots.symbols_with_last_error > 0 && <small className="tone-short-text">{data.health.jobs.market_snapshots.symbols_with_last_error} cached symbols have a latest refresh error</small>}</div>
          <div className="operational-databases"><strong>Storage checks</strong>{Object.entries(data.health.databases).map(([name, state]) => <span key={name}><i className={`status-dot ${state === 'available' ? 'dot-good' : 'dot-muted'}`} />{name.replaceAll('_', ' ')}: {state}</span>)}</div>
        </div> : <EmptyState title="Health status unavailable" detail="The application could not retrieve component health details." />}
      </section>
    </div>
    <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Analysis and reference information only. No order execution or exchange account access. Always verify source data and timestamps before making decisions.</p></div>
  </section>;
}

function PageHeading({ lastUpdated, onRefresh, loading, stale }: { lastUpdated: string | null; onRefresh: () => void; loading: boolean; stale: boolean }) {
  return <div className="page-heading"><div><span className="eyebrow">BANKRUPT AI · MARKET OVERVIEW <span className="eyebrow-line" /></span><h1>Dashboard</h1><p>Signals, data availability, and provider status in one view. We analyze the market. You decide your fate.</p></div><div className="heading-actions"><span className="updated-at">{lastUpdated ? `Updated ${new Intl.DateTimeFormat(undefined, { timeStyle: 'short' }).format(new Date(lastUpdated))}` : 'Awaiting data'}</span>{stale && <span className="tag tone-warn" title="The last successful refresh is older than three refresh cycles.">Stale data</span>}<button className="button button-refresh" onClick={onRefresh} disabled={loading}><span aria-hidden="true" className={loading ? 'refresh-icon is-spinning' : 'refresh-icon'}>↻</span>{loading ? 'Refreshing' : 'Refresh'}</button></div></div>;
}

function MetricCard({ label, value, detail, icon, tone, error, onRetry }: {
  label: string; value: string; detail: string; icon: string; tone: string; error?: string; onRetry: () => void;
}) {
  return <article className="metric-card"><div className="metric-top"><span className="metric-label">{label}</span><span className={`metric-icon ${tone}`}>{icon}</span></div><strong className="metric-value">{error ? '—' : value}</strong><div className="metric-detail">{error ? <button className="text-action" onClick={onRetry}>Retry this feed</button> : detail}</div></article>;
}
