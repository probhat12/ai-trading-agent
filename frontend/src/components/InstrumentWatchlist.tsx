import type { Instrument, MarketSnapshot } from '../api/contracts';
import { EmptyState } from './States';

export interface WatchlistResolution {
  status: 'resolving' | 'supported' | 'ambiguous' | 'unsupported' | 'error';
  instrument?: Instrument;
  listings?: Instrument[];
  message?: string;
}

function price(value: number | null) {
  return value === null || !Number.isFinite(value) ? '—' : new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function age(seconds: number | null) {
  if (seconds === null || !Number.isFinite(seconds) || seconds < 0) return 'Age unavailable';
  if (seconds < 60) return `${Math.floor(seconds)}s old`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m old`;
  return `${(seconds / 3600).toFixed(1)}h old`;
}

function freshness(snapshot: MarketSnapshot | undefined) {
  if (!snapshot) return 'Snapshot unavailable';
  if (snapshot.status === 'fresh') return `FRESH · ${age(snapshot.freshness_seconds)}`;
  if (snapshot.status === 'stale') return `STALE CACHE · ${age(snapshot.freshness_seconds)}`;
  if (snapshot.status === 'ambiguous') return 'Ambiguous pair · no live quote';
  if (snapshot.status === 'unsupported') return 'Unsupported · no live quote';
  return snapshot.reason ?? 'Snapshot unavailable';
}

export function InstrumentWatchlist({
  ids,
  resolutions,
  snapshots,
  loading,
  snapshotError,
  storageNotice,
  onRemove,
}: {
  ids: string[];
  resolutions: Record<string, WatchlistResolution>;
  snapshots: Record<string, MarketSnapshot>;
  loading: boolean;
  snapshotError: string | null;
  storageNotice: string | null;
  onRemove: (instrumentId: string) => void;
}) {
  return <section className="instrument-watchlist" aria-label="Instrument watchlist">
    <div className="watchlist-heading"><div><span className="eyebrow">BROWSER ONLY · {ids.length}/20</span><h3>My watchlist</h3></div></div>
    {storageNotice && <p className="watchlist-notice" role="status">{storageNotice}</p>}
    {snapshotError && <p className="watchlist-error" role="alert">Binance snapshots could not be loaded: {snapshotError}</p>}
    {loading && <p className="instrument-search-state" role="status">Resolving saved instruments and loading supported snapshots…</p>}
    {!ids.length ? <EmptyState title="Your watchlist is empty" detail="Search for a crypto instrument and verify its Binance Spot listing before adding it." />
      : <ul className="watchlist-items">{ids.map((id) => {
        const resolution = resolutions[id];
        const snapshot = snapshots[id];
        const supported = resolution?.status === 'supported';
        const label = resolution?.status === 'ambiguous' ? 'AMBIGUOUS'
          : resolution?.status === 'unsupported' ? 'UNSUPPORTED'
            : resolution?.status === 'error' ? 'UNAVAILABLE'
              : resolution?.status === 'supported' ? 'BINANCE SPOT VERIFIED'
                : 'RESOLVING';
        const live = supported && snapshot && (snapshot.status === 'fresh' || snapshot.status === 'stale') && snapshot.last_price !== null;
        return <li className="watchlist-item" key={id}>
          <div className="watchlist-asset">
            <strong>{resolution?.instrument?.name ?? id}</strong>
            <span>{resolution?.instrument?.symbol ?? id} · {id}</span>
            <small className={`instrument-availability availability-${resolution?.status ?? 'resolving'}`}>{label}{supported && resolution.instrument?.provider_symbol ? ` · ${resolution.instrument.provider_symbol}` : ''}</small>
            {resolution?.status === 'ambiguous' && <small>Verified choices: {resolution.listings?.map((item) => item.provider_symbol ?? item.symbol).join(', ') || 'listing details unavailable'}. Live quotes are unavailable for this ambiguous instrument ID.</small>}
            {(resolution?.message || (supported && snapshot && !live)) && <small>{resolution?.message ?? freshness(snapshot)}</small>}
          </div>
          <div className="watchlist-quote">
            {live ? <><strong>{price(snapshot.last_price)}</strong><span>{snapshot.status === 'stale' ? `STALE CACHE · ${age(snapshot.freshness_seconds)}` : `FRESH · ${age(snapshot.freshness_seconds)}`}</span><small>24h {snapshot.price_change_percent_24h === null ? '—' : `${snapshot.price_change_percent_24h > 0 ? '+' : ''}${snapshot.price_change_percent_24h.toFixed(2)}%`}</small></>
              : <><strong className="value-muted">No live quote</strong><span>{resolution?.status === 'ambiguous' ? 'AMBIGUOUS PAIR' : resolution?.status === 'unsupported' ? 'UNSUPPORTED' : supported ? 'SNAPSHOT UNAVAILABLE' : 'NOT QUOTED'}</span></>}
            <button className="button watchlist-remove" onClick={() => onRemove(id)} aria-label={`Remove ${id} from watchlist`}>Remove</button>
          </div>
        </li>;
      })}</ul>}
    <p className="watchlist-footnote">Watchlist IDs are stored only in this browser. Saved status and prices are never reused; Binance support is checked again when the dashboard loads.</p>
  </section>;
}
