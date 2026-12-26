import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { api } from '../api/client';
import type { MarketMover, MarketMovers, Quote } from '../api/contracts';
import { EmptyState, ErrorState, LoadingState } from './States';

const SYMBOLS = ['BTC/USDT', 'ETH/USDT', 'EUR/USD', 'XAU/USDT'];

function price(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function percent(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
}

function MoverRow({ item }: { item: MarketMover }) {
  return <li>
    <span><strong>{item.symbol}</strong> <small>{item.name}</small></span>
    <span className={(item.change_24h_percent ?? 0) >= 0 ? 'tone-good-text' : 'tone-short-text'}>{percent(item.change_24h_percent)}</span>
    <span>{price(item.price)}</span>
  </li>;
}

/** Public market data preview for guest pages. It never calls protected APIs. */
export function GuestMarketOverview() {
  const [quotes, setQuotes] = useState<Quote[] | null>(null);
  const [movers, setMovers] = useState<MarketMovers | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    Promise.allSettled([api.marketQuotes(SYMBOLS, 'auto'), api.marketMovers(4)]).then(([quoteResult, moverResult]) => {
      if (!active) return;
      if (quoteResult.status === 'fulfilled') setQuotes(quoteResult.value.items);
      else setError(quoteResult.reason instanceof Error ? quoteResult.reason.message : 'Public quotes are unavailable.');
      if (moverResult.status === 'fulfilled') setMovers(moverResult.value);
      else if (!error) setError(moverResult.reason instanceof Error ? moverResult.reason.message : 'Public movers are unavailable.');
    });
    return () => { active = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return <div className="guest-market-overview" aria-label="Public market overview">
    <section className="panel">
      <div className="panel-heading"><div><span className="eyebrow">PUBLIC MARKET OVERVIEW</span><h2>Live market quotes</h2></div>
        <Link className="button button-subtle" to="/market">Full overview</Link></div>
      {error && !quotes && !movers ? <ErrorState title="Public market data unavailable" detail={error} />
        : !quotes && !movers ? <LoadingState label="Loading public market data" />
          : <>
            {error && <p className="panel-footnote" role="status">{error}</p>}
            {quotes?.length ? <div className="quote-list">{quotes.map((quote) => <div className="quote-row" key={`${quote.market}-${quote.symbol}`}>
              <div className="quote-main"><strong>{quote.symbol}</strong><span>{quote.market.toUpperCase()} · {quote.source.replaceAll('_', ' ')}</span></div>
              <div className="quote-price"><strong>{price(quote.price)}</strong><span className={(quote.change_pct ?? 0) >= 0 ? 'quote-up' : 'quote-down'}>{percent(quote.change_pct)}</span></div>
              <span className={`tag ${quote.status === 'live' ? 'tone-good' : quote.status === 'stale' ? 'tone-warn' : 'tone-muted'}`}>{quote.status}</span>
            </div>)}</div> : <EmptyState title="No public quotes right now" detail="No provider returned a public quote." />}
          </>}
    </section>
    <section className="panel">
      <div className="panel-heading"><div><span className="eyebrow">24H MOVERS · NOT TRADE SIGNALS</span><h2>Top gainers and losers</h2></div>
        <span className="tag tone-muted">{movers ? `${movers.supported_count}/${movers.universe_size} mapped` : '—'}</span></div>
      {!movers ? <LoadingState label="Loading public movers" />
        : <div className="public-movers">
          <div><h3>Top gainers</h3>{movers.gainers.length ? <ul className="public-list">{movers.gainers.map((item) => <MoverRow key={item.symbol} item={item} />)}</ul> : <p className="page-note">No ranked movers.</p>}</div>
          <div><h3>Top losers</h3>{movers.losers.length ? <ul className="public-list">{movers.losers.map((item) => <MoverRow key={item.symbol} item={item} />)}</ul> : <p className="page-note">No ranked movers.</p>}</div>
        </div>}
      <p className="panel-footnote">Public CoinGecko ranking context only. These are market movers, not trade signals.</p>
    </section>
  </div>;
}
