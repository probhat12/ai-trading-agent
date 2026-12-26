import { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';
import type { NewsEvent, NewsStatus } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const date = (value: string | null) => value ? new Date(value).toLocaleString() : 'Publisher timestamp unavailable';
const titleCase = (value: string) => value.replaceAll('_', ' ');

export function NewsPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [status, setStatus] = useState<NewsStatus | null>(null);
  const [items, setItems] = useState<NewsEvent[]>([]);
  const [instrument, setInstrument] = useState('');
  const [freshness, setFreshness] = useState<'fresh' | 'stale' | ''>('fresh');
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reload, setReload] = useState(0);
  const retry = useCallback(() => setReload((n) => n + 1), []);

  useEffect(() => {
    if (guest) { setLoading(false); return; }
    let active = true;
    const params = { instrument_id: instrument || undefined, freshness: freshness || undefined, limit: 25, offset };
    setLoading(true); setError(null);
    Promise.allSettled([api.newsStatus(), api.newsEvents(params)]).then(([provider, page]) => {
      if (!active) return;
      if (provider.status === 'fulfilled') setStatus(provider.value);
      if (page.status === 'fulfilled') { setItems(page.value.items); setTotal(page.value.total); }
      else setError(page.reason instanceof Error ? page.reason.message : 'News events could not be loaded.');
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [guest, instrument, freshness, offset, reload]);

  if (guest) return <section className="page-content news-page">
    <div className="page-heading"><div><span className="eyebrow">FREE PUBLIC SOURCE · GDELT <span className="eyebrow-line" /></span><h1>News intelligence</h1><p>Source-linked headlines and conservative title-based risk labels. No sentiment score is computed.</p></div></div>
    <GuestLock title="Sign in or create an account to read news intelligence."
      detail="Collected headlines, source links, asset matches and risk labels are available to signed-in members with an active trial or subscription. Public market data and charts remain open." />
    <div className="guest-preview-grid">
      <section className="panel guest-preview-card"><span className="eyebrow">GDELT DOC 2.0</span><h2>Source-linked headlines</h2><p>Original publisher links and timestamp provenance are preserved for every headline.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">RISK LABELS</span><h2>Title-based context</h2><p>Deterministic category and market-risk labels from headline text, never synthetic sentiment.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">ASSET MATCH</span><h2>Instrument links</h2><p>Matched crypto and market symbols help connect headlines to the market overview.</p><span className="tag tone-warn">MEMBERS</span></section>
    </div>
  </section>;

  return <section className="page-content news-page">
    <div className="page-heading"><div><span className="eyebrow">FREE PUBLIC SOURCE · GDELT <span className="eyebrow-line" /></span><h1>News intelligence</h1><p>Source-linked headlines and conservative title-based risk labels. No sentiment score is computed.</p></div><button className="button" onClick={retry}>Refresh</button></div>
    <section className="panel news-provider" aria-label="News provider status">
      <div><span className="eyebrow">COLLECTION HEALTH</span><h2>GDELT DOC 2.0</h2><p>Last successful collection: {status ? status.last_success_at ? date(status.last_success_at) : 'No successful collection yet' : 'Provider status unavailable'}{status?.result_age_seconds !== null && status?.result_age_seconds !== undefined ? ` · ${Math.max(0, Math.floor(status.result_age_seconds / 60))} minutes ago` : ''}</p></div>
      <span className={`tag ${!status ? 'tone-short' : !status.enabled ? 'tone-muted' : status.is_stale || status.availability !== 'available' ? 'tone-short' : 'tone-good'}`}>{!status ? 'STATUS UNAVAILABLE' : !status.enabled ? 'DISABLED' : status.is_stale ? 'STALE' : status.availability.toUpperCase()}</span>
      {status?.last_error_type && <p role="status" className="news-warning">Latest collection error: {status.last_error_type}. Previously collected events remain available.</p>}
    </section>
    <section className="panel">
      <div className="news-toolbar"><label>Instrument<select value={instrument} onChange={(event) => { setInstrument(event.target.value); setOffset(0); }}><option value="">All matched instruments</option><option value="coingecko:bitcoin">BTC · Bitcoin</option><option value="coingecko:ethereum">ETH · Ethereum</option><option value="coingecko:solana">SOL · Solana</option><option value="coingecko:binancecoin">BNB · BNB</option></select></label><label>Freshness<select value={freshness} onChange={(event) => { setFreshness(event.target.value as typeof freshness); setOffset(0); }}><option value="fresh">Fresh only</option><option value="stale">Stale only</option><option value="">All</option></select></label><span className="news-count">{total} events</span></div>
      {loading ? <LoadingState label="Loading news events" /> : error ? <ErrorState title="News events unavailable" detail={error} onRetry={retry} /> : !items.length ? <EmptyState title="No news events match" detail={status?.enabled ? 'No matching headlines are currently stored. The service does not create synthetic news.' : 'News collection is disabled. Configure NEWS_INTELLIGENCE_ENABLED to collect free GDELT results.'} /> : <div className="news-list">{items.map((item) => <article className="news-card" key={item.news_id}>
        <div className="news-card-top"><span className={`tag ${item.freshness_status === 'fresh' ? 'tone-good' : 'tone-muted'}`}>{item.freshness_status.toUpperCase()}</span><span className="tag tone-muted">{titleCase(item.market_risk)} title rule</span><span className="tag tone-muted">{titleCase(item.evidence_status)}</span></div>
        <h2><a href={item.original_url} target="_blank" rel="noopener noreferrer">{item.title}<span className="sr-only"> (opens source)</span></a></h2>
        <div className="news-meta"><strong>{item.publisher_domain}</strong><span>Published: {date(item.source_published_at)}</span><span>GDELT observed: {date(item.gdelt_seen_at)}</span></div>
        <p className="news-rationale">{item.rationale}</p>
        <div className="news-card-foot"><span>{titleCase(item.category)} · {titleCase(item.importance)} · {item.assets.length ? item.assets.map((asset) => `${asset.symbol} (${asset.evidence.replaceAll('_', ' ')})`).join(', ') : 'No specific instrument match'}</span><small>{item.timestamp_provenance} · {item.attribution}; title-only rule confidence {Math.round(item.rule_confidence * 100)}% (not source verification)</small></div>
      </article>)}</div>}
      {total > 25 && <nav className="pagination" aria-label="News pages"><button className="button" disabled={!offset || loading} onClick={() => setOffset((n) => Math.max(0, n - 25))}>← Previous</button><span>Page {Math.floor(offset / 25) + 1} of {Math.ceil(total / 25)}</span><button className="button" disabled={offset + 25 >= total || loading} onClick={() => setOffset((n) => n + 25)}>Next →</button></nav>}
    </section>
    <p className="news-disclaimer">Risk labels and asset matches are deterministic inferences from headline text. They are not verified facts or measured sentiment, and they do not override market data. Original publisher links and timestamp provenance are preserved.</p>
  </section>;
}
