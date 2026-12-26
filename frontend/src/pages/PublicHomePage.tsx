import { useCallback, useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api, ApiError } from '../api/client';
import type { Instrument, MarketCollectionResponse, MarketMover, MarketMovers, MarketSnapshot, Quote } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { EmptyState, LoadingState } from '../components/States';

const QUOTE_SYMBOLS = ['BTC/USDT', 'ETH/USDT', 'EUR/USD', 'GBP/USD', 'XAUT/USDT', 'XAG/USD'];

function formatPrice(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function formatPercent(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
}

function formatUsd(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (Math.abs(value) >= 1_000_000_000) return `$${(value / 1_000_000_000).toFixed(2)}B`;
  if (Math.abs(value) >= 1_000_000) return `$${(value / 1_000_000).toFixed(2)}M`;
  if (Math.abs(value) >= 1_000) return `$${(value / 1_000).toFixed(1)}K`;
  return `$${value.toFixed(2)}`;
}

function formatTimestamp(value: string | null | undefined) {
  if (!value) return 'Timestamp unavailable';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return 'Timestamp unavailable';
  return `${new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' }).format(date)} UTC`;
}

function formatAge(seconds: number | null | undefined) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return 'Age unavailable';
  if (seconds < 60) return `${Math.floor(seconds)}s old`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m old`;
  return `${(seconds / 3600).toFixed(1)}h old`;
}

function tone(status: string) {
  if (['live', 'fresh', 'available', 'collected'].includes(status)) return 'tone-good';
  if (['stale', 'partial', 'degraded'].includes(status)) return 'tone-warn';
  return 'tone-muted';
}

function errorText(error: unknown) {
  return error instanceof ApiError ? error.message : 'The market-data service could not be reached.';
}

function MoverList({ title, items }: { title: string; items: MarketMover[] }) {
  return <div>
    <h3>{title}</h3>
    {items.length === 0 ? <p className="page-note">No ranked movers are available right now.</p> :
      <ul className="public-list">{items.map((item) => <li key={`${item.asset_class}:${item.symbol}`}>
        <span><strong>{item.symbol}</strong> <small>{item.name}</small></span>
        <span className={item.change_24h_percent !== null && item.change_24h_percent >= 0 ? 'tone-good-text' : 'tone-short-text'}>
          {formatPercent(item.change_24h_percent)}
        </span>
        <span>{formatPrice(item.price)}</span>
      </li>)}</ul>}
  </div>;
}

function SnapshotPrice({ instrument, snapshot }: { instrument: Instrument; snapshot: MarketSnapshot | undefined }) {
  if (snapshot && (snapshot.status === 'fresh' || snapshot.status === 'stale') && snapshot.last_price !== null) {
    return <span>
      {formatPrice(snapshot.last_price)} <span className={`tag ${tone(snapshot.status)}`}>{snapshot.status === 'fresh' ? 'BINANCE LIVE' : 'STALE'}</span>
    </span>;
  }
  return <span>{formatPrice(instrument.current_price)} <span className="tag tone-muted">COINGECKO INDICATIVE</span></span>;
}

export function PublicHomePage() {
  const auth = useOptionalAuth();
  const [quotes, setQuotes] = useState<Quote[] | null>(null);
  const [movers, setMovers] = useState<MarketMovers | null>(null);
  const [collection, setCollection] = useState<MarketCollectionResponse | null>(null);
  const [crypto, setCrypto] = useState<Instrument[] | null>(null);
  const [snapshots, setSnapshots] = useState<Record<string, MarketSnapshot>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [refreshing, setRefreshing] = useState(false);
  const [refresh, setRefresh] = useState(0);

  const load = useCallback(() => setRefresh((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    setRefreshing(true);
    const nextErrors: Record<string, string> = {};
    Promise.allSettled([
      api.marketQuotes(QUOTE_SYMBOLS, 'auto'),
      api.marketMovers(5),
      api.marketCollection(undefined, 12),
      api.cryptoTop(12),
    ]).then(async (results) => {
      if (!active) return;
      const [quoteResult, moverResult, collectionResult, cryptoResult] = results;
      if (quoteResult.status === 'fulfilled') setQuotes(quoteResult.value.items);
      else { setQuotes(null); nextErrors.quotes = errorText(quoteResult.reason); }
      if (moverResult.status === 'fulfilled') setMovers(moverResult.value);
      else { setMovers(null); nextErrors.movers = errorText(moverResult.reason); }
      if (collectionResult.status === 'fulfilled') setCollection(collectionResult.value);
      else { setCollection(null); nextErrors.collection = errorText(collectionResult.reason); }
      if (cryptoResult.status === 'fulfilled') {
        setCrypto(cryptoResult.value);
        if (cryptoResult.value.length > 0) {
          try {
            const items = await api.marketSnapshots(cryptoResult.value.map((item) => item.instrument_id));
            if (!active) return;
            setSnapshots(Object.fromEntries(items.map((item) => [item.instrument_id, item])));
          } catch (error) {
            if (active) { setSnapshots({}); nextErrors.snapshots = errorText(error); }
          }
        }
      } else { setCrypto(null); nextErrors.crypto = errorText(cryptoResult.reason); }
      if (!active) return;
      setErrors(nextErrors);
      setRefreshing(false);
    });
    return () => { active = false; };
  }, [refresh]);

  const loading = quotes === null && movers === null && collection === null && crypto === null && Object.keys(errors).length === 0;

  return <div className="page-content">
    <div className="page-heading">
      <div>
        <span className="eyebrow">PUBLIC MARKET DATA <span className="eyebrow-line" /></span>
        <h1>Market overview</h1>
        <p>Crypto prices, movers, volume, volatility, liquidity and charts are available without an account. Live signals, scanner results, predictions, news, whales and admin require sign in.</p>
      </div>
      <div className="heading-actions">
        <Link className="button" to="/charts">Open charts</Link>
        {auth?.user ? <Link className="button" to="/billing">Open billing</Link> : <Link className="button button-primary" to="/register">Start free trial</Link>}
        <button className="button button-refresh" onClick={load} disabled={refreshing}>
          <span className={refreshing ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh
        </button>
      </div>
    </div>

    {loading && <LoadingState label="Loading public market data" />}

    {errors.quotes && <p className="filter-validation" role="alert">Quotes: {errors.quotes}</p>}
    {errors.movers && <p className="filter-validation" role="alert">Movers: {errors.movers}</p>}
    {errors.collection && <p className="filter-validation" role="alert">Market collection: {errors.collection}</p>}
    {errors.crypto && <p className="filter-validation" role="alert">Crypto catalogue: {errors.crypto}</p>}
    {errors.snapshots && <p className="page-note">Live Binance snapshots unavailable: {errors.snapshots}. Indicative CoinGecko references are shown separately.</p>}

    <div className="dashboard-grid">
      <section className="panel" aria-labelledby="public-quotes-title">
        <div className="panel-heading">
          <div><span className="eyebrow">PRICES</span><h2 id="public-quotes-title">Live market quotes</h2></div>
        </div>
        {quotes === null ? <p className="page-note">Loading quotes…</p> : quotes.length === 0 ? <EmptyState title="No quotes available" detail="No provider returned a quote." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">Symbol</th><th scope="col">Price</th><th scope="col">Change</th><th scope="col">Source</th><th scope="col">Status</th><th scope="col">Received</th></tr></thead>
            <tbody>{quotes.map((quote) => <tr key={quote.symbol}>
              <td><strong>{quote.symbol}</strong></td>
              <td>{quote.price === null ? '—' : formatPrice(quote.price)}</td>
              <td>{formatPercent(quote.change_pct)}</td>
              <td>{quote.source.replaceAll('_', ' ')}</td>
              <td><span className={`tag ${tone(quote.status)}`}>{quote.status}</span>{quote.reason && <small className="page-note"> {quote.reason}</small>}</td>
              <td>{quote.received_at ? formatTimestamp(quote.received_at) : '—'}</td>
            </tr>)}</tbody>
          </table></div>}
      </section>

      <section className="panel" aria-labelledby="public-movers-title">
        <div className="panel-heading">
          <div><span className="eyebrow">24H MOVERS</span><h2 id="public-movers-title">Market movers</h2></div>
          {movers?.as_of && <span className="count-chip">{formatTimestamp(movers.as_of)}</span>}
        </div>
        {movers === null ? <p className="page-note">Loading movers…</p> : <>
          {movers.stale && <p className="chart-warning">The ranked universe is stale.</p>}
          {movers.error && <p className="chart-warning">Provider error: {movers.error}</p>}
          <p className="page-note">{movers.note} Universe: {movers.universe_size}, supported: {movers.supported_count}.</p>
          <div className="public-movers"><MoverList title="Top gainers" items={movers.gainers} /><MoverList title="Top losers" items={movers.losers} /></div>
        </>}
      </section>

      <section className="panel" aria-labelledby="public-crypto-title">
        <div className="panel-heading">
          <div><span className="eyebrow">TOP CRYPTO</span><h2 id="public-crypto-title">Top crypto assets</h2></div>
          {crypto && <span className="count-chip">{crypto.length} of top 100</span>}
        </div>
        {crypto === null ? <p className="page-note">Loading crypto assets…</p> : crypto.length === 0 ? <EmptyState title="Crypto catalogue unavailable" detail="No assets were returned." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th scope="col">#</th><th scope="col">Asset</th><th scope="col">Price</th><th scope="col">24h change</th><th scope="col">Snapshot time</th></tr></thead>
            <tbody>{crypto.map((item) => {
              const snapshot = snapshots[item.instrument_id];
              return <tr key={item.instrument_id}>
                <td>{item.rank ?? '—'}</td>
                <td><strong>{item.symbol}</strong> <small>{item.name}</small></td>
                <td><SnapshotPrice instrument={item} snapshot={snapshot} /></td>
                <td>{formatPercent(snapshot?.price_change_percent_24h ?? item.change_24h_percent)}</td>
                <td>{snapshot?.provider_timestamp ? formatTimestamp(snapshot.provider_timestamp) : item.freshness_at ? formatTimestamp(item.freshness_at) : '—'}</td>
              </tr>;
            })}</tbody>
          </table></div>}
      </section>

      <section className="panel" aria-labelledby="public-collection-title">
        <div className="panel-heading">
          <div><span className="eyebrow">COLLECTED METRICS</span><h2 id="public-collection-title">Volume, volatility and liquidity</h2></div>
          {collection && <span className={`tag ${tone(collection.is_stale ? 'stale' : collection.status)}`}>{collection.is_stale ? 'STALE' : collection.status}</span>}
        </div>
        {collection === null ? <p className="page-note">Loading market metrics…</p> : <>
          <p className="page-note">Checked: {formatTimestamp(collection.checked_at)} · {collection.coverage.instruments} instruments ·
            {collection.data_age_seconds !== null ? ` data ${formatAge(collection.data_age_seconds)}` : ' age unavailable'}{collection.last_error_type ? ` · last error ${collection.last_error_type}` : ''}</p>
          {collection.is_stale && <p className="chart-warning">The stored market metrics are stale. Values below are the last collected values.</p>}
          {collection.items.length === 0 ? <EmptyState title="No collected metrics yet" detail={collection.note} /> :
            <div className="table-scroll"><table className="admin-table">
              <thead><tr><th scope="col">Symbol</th><th scope="col">Class</th><th scope="col">Price</th><th scope="col">Volume</th><th scope="col">Volatility</th><th scope="col">Liquidity</th><th scope="col">Status</th><th scope="col">Candles as of</th></tr></thead>
              <tbody>{collection.items.map((row) => <tr key={`${row.market_type}:${row.symbol}`}>
                <td><strong>{row.symbol}</strong></td>
                <td>{row.asset_class}</td>
                <td>{formatPrice(row.price)}</td>
                <td>{formatUsd(row.volume_24h)}</td>
                <td>{row.volatility_percent === null ? '—' : `${row.volatility_percent.toFixed(2)}%`}</td>
                <td>{formatUsd(row.liquidity_usd)}</td>
                <td><span className={`tag ${tone(row.status)}`}>{row.status}</span>{row.reason && <small className="page-note"> {row.reason}</small>}</td>
                <td>{row.candles_as_of ? formatTimestamp(row.candles_as_of) : '—'}</td>
              </tr>)}</tbody>
            </table></div>}
        </>}
      </section>
    </div>
    <p className="page-note">Public data only. No prices are simulated. Sign in for live signals, scanner diagnostics and advanced analysis.</p>
  </div>;
}
