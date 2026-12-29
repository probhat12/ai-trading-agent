import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { CandleResponse, Instrument, MarketDataSources, MarketTimeframes, Quote } from '../api/contracts';
import { MarketChart } from '../components/MarketChart';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const FALLBACK_TIMEFRAMES = ['1m', '5m', '15m', '1h', '4h', '1d'];
const DEFAULT_TIMEFRAME = '1h';
const CHART_LIMIT = 500;
const SYMBOL_SUGGESTIONS = [
  'BTC/USDT', 'ETH/USDT', 'SOL/USDT', 'BNB/USDT',
  'EUR/USD', 'GBP/USD', 'USD/JPY', 'AUD/USD', 'USD/CAD', 'USD/CHF',
];

type ChartState =
  | { status: 'loading' }
  | { status: 'ready'; data: CandleResponse }
  | { status: 'error'; error: unknown };

type QuoteState =
  | { status: 'loading' }
  | { status: 'ready'; quote: Quote }
  | { status: 'error'; message: string };

function chartErrorCopy(error: unknown): { title: string; detail: string } {
  if (error instanceof ApiError) {
    if (error.kind === 'http') {
      if (error.status === 401) return { title: 'Session expired', detail: 'Your session ended. Sign in again to load market data.' };
      if (error.status === 403) return { title: 'Access denied', detail: 'This account is not permitted to read market data.' };
      if (error.status === 429) {
        const retry = error.retryAfterSeconds;
        const retryNote = retry === undefined
          ? ''
          : ` The provider asked to retry in ${retry} second${retry === 1 ? '' : 's'}.`;
        return {
          title: 'Rate limit reached',
          detail: `The Twelve Data request budget for this minute or day is exhausted. Crypto charts use Binance and remain available; try forex again after the budget resets.${retryNote}`,
        };
      }
      if (error.status === 503) return {
        title: 'Market data provider unavailable',
        detail: 'The provider is closed or unreachable right now. Forex requests stop while the weekly FX session is closed; try again later.',
      };
      if (error.status === 422) return {
        title: 'Symbol not accepted',
        detail: 'Use a Binance Spot pair such as BTC/USDT, or a forex pair such as EUR/USD.',
      };
      return { title: 'Could not load candles', detail: `The market data API returned HTTP ${error.status}.` };
    }
    if (error.kind === 'timeout') return { title: 'Chart request timed out', detail: 'The provider took too long to answer. Try again in a moment.' };
    if (error.kind === 'offline') return { title: 'Market data offline', detail: 'The API could not be reached. Check the connection and try again.' };
    if (error.kind === 'invalid_response') return { title: 'Unexpected chart data', detail: 'The API response did not match the candle contract, so nothing was drawn.' };
    return { title: 'Could not load candles', detail: error.message };
  }
  return { title: 'Could not load candles', detail: error instanceof Error ? error.message : 'The market data API could not be reached.' };
}

function formatPrice(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function formatAge(seconds: number | null | undefined) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return 'Age unavailable';
  if (seconds < 60) return `${Math.floor(seconds)}s old`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m old`;
  return `${(seconds / 3600).toFixed(1)}h old`;
}

function formatTimestamp(value: string | null) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : `${new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date)} UTC`;
}

function QuoteStrip({ quote }: { quote: Quote }) {
  const isLive = quote.status === 'live';
  const heading = isLive ? 'LIVE QUOTE' : quote.status === 'stale' ? 'STALE QUOTE' : 'QUOTE UNAVAILABLE';
  return <div>
    <div className="chart-stat-strip">
      <span><small>{heading} · {quote.source.replaceAll('_', ' ').toUpperCase()}</small>
        <strong>{quote.price === null ? '—' : formatPrice(quote.price)} {!isLive && <span className="tag tone-warn">{quote.status.toUpperCase()}</span>}</strong></span>
      <span><small>BID / ASK</small><strong>{quote.bid === null ? '—' : formatPrice(quote.bid)} / {quote.ask === null ? '—' : formatPrice(quote.ask)}</strong></span>
      <span><small>CHANGE</small><strong className={(quote.change_pct ?? 0) >= 0 ? 'chart-up' : 'chart-down'}>
        {quote.change_pct === null ? '—' : `${quote.change_pct > 0 ? '+' : ''}${quote.change_pct.toFixed(2)}%`}
      </strong></span>
      <span><small>RECEIVED</small><strong>{formatTimestamp(quote.received_at) ?? '—'}</strong></span>
    </div>
    {!isLive && quote.reason && <p className={`chart-note ${quote.status === 'unavailable' ? 'chart-warning' : ''}`}>{quote.reason}</p>}
  </div>;
}

function ProviderStatus({ sources, error }: { sources: MarketDataSources | null; error: string | null }) {
  if (error) return <p className="chart-note">Provider status unavailable: {error}</p>;
  if (!sources) return <p className="chart-note">Loading provider status…</p>;
  return <div className="chart-provider-grid">{sources.providers.map((provider) => {
    const budget = provider.budget;
    const session = provider.market_session;
    return <div className="chart-provider" key={provider.provider}>
      <div className="chart-provider-head"><strong>{provider.provider.replaceAll('_', ' ')}</strong>
        <span className={`tag ${provider.availability === 'available' ? 'tone-good' : 'tone-muted'}`}>{provider.availability}</span></div>
      <span>{provider.market.toUpperCase()} · {provider.metered ? 'metered provider' : 'public, unmetered'}</span>
      {session && <span>FX session: {session.open ? 'open' : 'closed'}{!session.open && session.next_open_at ? ` · next open ${formatTimestamp(session.next_open_at)}` : ''}</span>}
      {budget?.enabled && budget.daily_remaining !== undefined && budget.daily_limit !== undefined && <span>
        Budget: {budget.daily_remaining}/{budget.daily_limit} credits remaining today{budget.exhausted ? ' · exhausted' : ''}
      </span>}
      <small>{provider.note}</small>
    </div>;
  })}</div>;
}

export function ChartsPage() {
  const [symbolInput, setSymbolInput] = useState('BTC/USDT');
  const [symbol, setSymbol] = useState('BTC/USDT');
  const [searchResults, setSearchResults] = useState<Instrument[]>([]);
  const [timeframe, setTimeframe] = useState(DEFAULT_TIMEFRAME);
  const [catalogue, setCatalogue] = useState<MarketTimeframes | null>(null);
  const [sources, setSources] = useState<MarketDataSources | null>(null);
  const [sourcesError, setSourcesError] = useState<string | null>(null);
  const [state, setState] = useState<ChartState>({ status: 'loading' });
  const [quoteState, setQuoteState] = useState<QuoteState>({ status: 'loading' });
  const [reloadToken, setReloadToken] = useState(0);

  const reload = useCallback(() => setReloadToken((value) => value + 1), []);
  const applySymbol = useCallback(() => {
    const next = symbolInput.trim();
    if (!next) return;
    if (next === symbol) reload(); else setSymbol(next);
  }, [symbolInput, symbol, reload]);

  useEffect(() => {
    const query = symbolInput.trim();
    if (query.length < 2) {
      setSearchResults([]);
      return;
    }
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      void api.instruments(query, { signal: controller.signal })
        .then((items) => {
          if (!controller.signal.aborted) setSearchResults(items.slice(0, 12));
        })
        .catch(() => {
          if (!controller.signal.aborted) setSearchResults([]);
        });
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [symbolInput]);

  const chooseSymbol = useCallback((next: string) => {
    setSymbolInput(next);
    setSymbol(next);
    setSearchResults([]);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void api.marketTimeframes({ signal: controller.signal })
      .then((value) => { if (!controller.signal.aborted) setCatalogue(value); })
      .catch(() => { /* the fallback timeframe list keeps the selector usable */ });
    void api.marketDataSources({ signal: controller.signal })
      .then((value) => { if (!controller.signal.aborted) { setSources(value); setSourcesError(null); } })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setSourcesError(error instanceof Error ? error.message : 'Provider status unavailable.');
      });
    return () => controller.abort();
  }, [reloadToken]);

  useEffect(() => {
    const controller = new AbortController();
    setQuoteState({ status: 'loading' });
    void api.marketQuotes([symbol], 'auto', { signal: controller.signal })
      .then((response) => {
        if (controller.signal.aborted) return;
        const quote = response.items[0];
        setQuoteState(quote ? { status: 'ready', quote }
          : { status: 'error', message: 'The API returned no quote for this symbol.' });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
        setQuoteState({ status: 'error', message: error instanceof Error ? error.message : 'The quote service could not be reached.' });
      });
    return () => controller.abort();
  }, [symbol, reloadToken]);

  useEffect(() => {
    const controller = new AbortController();
    setState({ status: 'loading' });
    void api.marketCandles(symbol, { timeframe, limit: CHART_LIMIT, market: 'auto' }, { signal: controller.signal })
      .then((data) => { if (!controller.signal.aborted) setState({ status: 'ready', data }); })
      .catch((error: unknown) => {
        if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
        setState({ status: 'error', error });
      });
    return () => controller.abort();
  }, [symbol, timeframe, reloadToken]);

  const timeframes = useMemo(() => catalogue?.timeframes.map((entry) => entry.id) ?? FALLBACK_TIMEFRAMES, [catalogue]);
  const data = state.status === 'ready' ? state.data : null;
  const firstClose = data?.candles[0]?.close ?? null;
  const lastCandle = data?.candles[data.candles.length - 1] ?? null;
  const change = lastCandle && firstClose ? lastCandle.close - firstClose : null;
  const changePercent = change !== null && firstClose ? (change / firstClose) * 100 : null;

  return <section className="page-content charts-page">
    <div className="page-heading">
      <div><span className="eyebrow">COMPLETED OHLCV <span className="eyebrow-line" /></span><h1>Market charts</h1>
        <p>Candles, volume and EMA overlays read straight from the market-data API. Nothing is filled in or simulated.</p></div>
      <div className="heading-actions"><button className="button button-refresh" onClick={reload} disabled={state.status === 'loading'}>
        <span className={state.status === 'loading' ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh
      </button></div>
    </div>

    <form className="panel charts-toolbar" onSubmit={(event) => { event.preventDefault(); applySymbol(); }}>
      <label className="charts-symbol">Symbol
        <input list="chart-symbol-suggestions" value={symbolInput} onChange={(event) => setSymbolInput(event.target.value)}
          placeholder="BTC/USDT or EUR/USD" autoComplete="off" spellCheck={false} />
        <datalist id="chart-symbol-suggestions">{SYMBOL_SUGGESTIONS.map((option) => <option value={option} key={option} />)}</datalist>
        {searchResults.length > 0 && <div className="chart-symbol-results" role="listbox">
          {searchResults.map((item) => <button type="button" className="chart-symbol-result" key={item.instrument_id}
            onClick={() => chooseSymbol(item.symbol)}>
            <strong>{item.symbol}</strong> <span>{item.name}</span> <small>{item.provider}</small>
          </button>)}
        </div>}
      </label>
      <div className="charts-timeframes" role="group" aria-label="Timeframe">
        <span>Timeframe</span>
        <div className="timeframe-group">{timeframes.map((frame) => <button type="button" key={frame}
          className={`timeframe-button${frame === timeframe ? ' is-active' : ''}`} aria-pressed={frame === timeframe}
          onClick={() => setTimeframe(frame)}>{frame}</button>)}</div>
      </div>
      <button className="button charts-load" type="button" onClick={applySymbol}>Load chart</button>
    </form>

    <div className="panel chart-panel">
      <div className="panel-heading">
        <div><span className="eyebrow">MARKET SERIES</span><h2>{symbol} · {timeframe}</h2></div>
        <div className="chart-badges">
          {data && <span className="count-chip">{data.market_type.toUpperCase()}</span>}
          {data && <span className="count-chip">{data.provider.replaceAll('_', ' ')}</span>}
          {data?.cached && <span className="count-chip">CACHED</span>}
          {data && <span className="count-chip">{data.returned} candles</span>}
        </div>
      </div>

      {quoteState.status === 'ready' && <QuoteStrip quote={quoteState.quote} />}
      {quoteState.status === 'error' && <p className="chart-note chart-warning">Quote unavailable: {quoteState.message}</p>}

      {state.status === 'loading' && <LoadingState label="Loading completed candles" />}
      {state.status === 'error' && (() => {
        const copy = chartErrorCopy(state.error);
        return <ErrorState title={copy.title} detail={copy.detail} onRetry={reload} />;
      })()}
      {state.status === 'ready' && data && data.candles.length === 0 && <EmptyState
        title="No completed candles for this request"
        detail="The provider returned no completed candles. Forex returns none while the weekly session is closed; choose crypto or another timeframe." />}
      {state.status === 'ready' && data && data.candles.length > 0 && <>
        <div className="chart-stat-strip">
          <span><small>LAST CLOSE</small><strong>{formatPrice(lastCandle?.close)}</strong></span>
          <span><small>CHANGE · {data.returned} CANDLES</small><strong className={(change ?? 0) >= 0 ? 'chart-up' : 'chart-down'}>
            {change === null || changePercent === null ? '—' : `${change >= 0 ? '+' : ''}${formatPrice(change)} (${changePercent.toFixed(2)}%)`}
          </strong></span>
          <span><small>DATA AGE</small><strong>{formatAge(data.data_age_seconds)}</strong></span>
          <span><small>PROVIDER</small><strong>{data.cached ? 'served from cache' : 'live request'}</strong></span>
        </div>
        <MarketChart candles={data.candles} indicators={data.indicators} signals={data.signals} symbol={data.symbol} timeframe={data.timeframe} />
        <div className="chart-footnotes">
          <p className="chart-note">Window {formatTimestamp(data.start) ?? '—'} → {formatTimestamp(data.end) ?? '—'} · fetched {formatTimestamp(data.fetched_at) ?? '—'}</p>
          {data.missing_count > 0 && data.market_type === 'crypto' && <p className="chart-note chart-warning">
            {data.missing_count} interval{data.missing_count === 1 ? '' : 's'} missing from this window. Gaps are reported, never filled.
          </p>}
          {data.market_session && <p className="chart-note">
            FX session {data.market_session.open ? 'open' : 'closed'}{!data.market_session.open && data.market_session.next_open_at
              ? ` · next open ${formatTimestamp(data.market_session.next_open_at)}` : ''}.
          </p>}
        </div>
      </>}
    </div>

    <section className="panel chart-sources-panel">
      <div className="panel-heading"><div><span className="eyebrow">DATA SOURCES</span><h2>Provider availability and quota</h2></div></div>
      <ProviderStatus sources={sources} error={sourcesError} />
    </section>

    <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span>
      <p>Charts show completed provider candles for analysis only. Forex data is metered and unavailable while the FX session is closed. No orders or exchange credentials are involved.</p>
    </div>
  </section>;
}
