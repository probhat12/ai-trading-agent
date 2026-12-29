import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { api } from '../api/client';
import type { WhaleEvent, WhaleEventKind, WhaleExchange, WhaleHealth, WhalePosition, WhaleStorage, WhaleTradeSummary, WhaleWallet } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const money = (value: number | null) => value === null ? 'Unavailable' : new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(value);
const timestamp = (value: string) => new Date(value).toLocaleString();

export function WhalesPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [health, setHealth] = useState<{ enabled: boolean; availability: string; last_error_type: string | null; items: WhaleHealth[]; min_trade_usd?: number; auto_prune?: boolean; storage?: WhaleStorage['status'] } | null>(null);
  const [storage, setStorage] = useState<WhaleStorage | null>(null);
  const [summaries, setSummaries] = useState<WhaleTradeSummary[]>([]);
  const [events, setEvents] = useState<WhaleEvent[]>([]);
  const [positions, setPositions] = useState<WhalePosition[]>([]);
  const [wallets, setWallets] = useState<WhaleWallet[]>([]);
  const [exchange, setExchange] = useState<WhaleExchange | ''>('');
  const [kind, setKind] = useState<WhaleEventKind | ''>('');
  const [walletFilter, setWalletFilter] = useState('');
  const [instrumentFilter, setInstrumentFilter] = useState('');
  const [offset, setOffset] = useState(0);
  const [eventTotal, setEventTotal] = useState(0);
  const [alertsOnly, setAlertsOnly] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [newExchange, setNewExchange] = useState<WhaleExchange>('hyperliquid');
  const [newAddress, setNewAddress] = useState('');
  const [newLabel, setNewLabel] = useState('');
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [lookupExchange, setLookupExchange] = useState<WhaleExchange>('hyperliquid');
  const [lookupAddress, setLookupAddress] = useState('');
  const [lookupPositions, setLookupPositions] = useState<WhalePosition[]>([]);
  const [lookupError, setLookupError] = useState<string | null>(null);
  const [looking, setLooking] = useState(false);

  const reload = useCallback(() => setRefresh((n) => n + 1), []);
  useEffect(() => {
    if (guest) { setLoading(false); return; }
    let active = true;
    setLoading(true); setError(null);
    Promise.all([api.whaleHealth(), api.whaleEvents({ exchange: exchange || undefined, event_kind: kind || undefined,
      wallet: walletFilter.trim() || undefined, instrument: instrumentFilter.trim() || undefined,
      alerts_only: alertsOnly, limit: 100, offset }), api.whalePositions(), api.whaleWallets(),
      api.whaleStorage(), api.whaleSummaries()])
      .then(([h, e, p, w, s, sm]) => { if (!active) return; setHealth(h); setEvents(e.items); setEventTotal(e.total); setPositions(p.items); setWallets(w); setStorage(s); setSummaries(sm); })
      .catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : 'Whale intelligence could not be loaded.'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [guest, exchange, kind, walletFilter, instrumentFilter, alertsOnly, offset, refresh]);
  useEffect(() => { const timer = window.setInterval(reload, 60_000); return () => window.clearInterval(timer); }, [reload]);

  async function addWallet(event: FormEvent) {
    event.preventDefault(); setSaving(true); setFormError(null);
    try {
      if (!auth?.csrfToken) throw new Error('Your session expired. Sign in again.');
      await api.addWhaleWallet({ exchange: newExchange, address: newAddress.trim(), label: newLabel.trim() || undefined }, auth.csrfToken);
      setNewAddress(''); setNewLabel(''); reload();
    } catch (reason) { setFormError(reason instanceof Error ? reason.message : 'Wallet could not be added.'); }
    finally { setSaving(false); }
  }
  async function toggleWallet(item: WhaleWallet) {
    if (!auth?.csrfToken) return;
    try { await api.setWhaleWalletActive(item.wallet_id, !item.active, auth.csrfToken); reload(); }
    catch (reason) { setFormError(reason instanceof Error ? reason.message : 'Wallet could not be updated.'); }
  }
  async function lookupWallet(event: FormEvent) {
    event.preventDefault(); setLooking(true); setLookupError(null);
    try {
      const result = await api.whaleLookup({ exchange: lookupExchange, address: lookupAddress.trim() });
      setLookupPositions(result.positions);
    } catch (reason) { setLookupError(reason instanceof Error ? reason.message : 'Wallet lookup failed.'); setLookupPositions([]); }
    finally { setLooking(false); }
  }

  if (guest) return <section className="page-content whale-page">
    <div className="page-heading"><div><span className="eyebrow">PUBLIC EXCHANGE DATA <span className="eyebrow-line" /></span><h1>Whale intelligence</h1><p>Read-only trade activity and exchange-reported positions for tracked accounts.</p></div></div>
    <div className="guest-preview-grid">
      <section className="panel guest-preview-card"><span className="eyebrow">HYPERLIQUID</span><h2>Large trades and positions</h2><p>Public trade activity, position changes and liquidation context for tracked accounts.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">LIGHTER</span><h2>Exchange-reported activity</h2><p>Read-only public market data with source, timing and quality labels.</p><span className="tag tone-warn">MEMBERS</span></section>
      <section className="panel guest-preview-card"><span className="eyebrow">TRACKED WALLETS</span><h2>Whale watchlists</h2><p>Monitor public wallets and keep a focused view of large-market activity.</p><span className="tag tone-warn">MEMBERS</span></section>
    </div>
    <GuestLock title="Sign in or create an account to unlock whale intelligence."
      detail="Whale events, verified positions, tracked wallets and advanced analytics are available to signed-in members with an active trial or subscription. Some wallet management actions remain administrator-only." />
  </section>;

  return <section className="page-content whale-page">
    <div className="page-heading"><div><span className="eyebrow">PUBLIC EXCHANGE DATA <span className="eyebrow-line" /></span><h1>Whale intelligence</h1><p>Read-only trade activity and exchange-reported positions for tracked accounts.</p></div>
      <div className="heading-actions"><button className="button button-refresh" onClick={reload} disabled={loading}>↻ Refresh</button></div></div>
    <div className="whale-status-grid">
      {health?.items.map((item) => <article className="panel whale-health" key={item.exchange}><div className="whale-health-title"><strong>{item.exchange === 'hyperliquid' ? 'Hyperliquid' : 'Lighter'}</strong><span className={`tag ${item.availability === 'available' ? 'tone-good' : item.availability === 'disabled' ? 'tone-muted' : 'tone-warn'}`}>{item.availability.replaceAll('_', ' ')}</span>{item.is_stale && <span className="tag tone-warn">Stale data</span>}</div>
        <p>{item.coverage_note}</p><div className="whale-health-meta"><span>{item.event_count.toLocaleString()} stored events</span><span>{item.tracked_wallet_count} tracked wallets</span><span>Last success: {item.last_success_at ? timestamp(item.last_success_at) : 'Never'}</span>{item.exchange === 'hyperliquid' && <span>Live trade stream: {item.public_trade_stream_status ?? 'not configured'}{item.public_trade_stream_last_connected_at ? ` · connected ${timestamp(item.public_trade_stream_last_connected_at)}` : ''}{item.public_trade_stream_error_type ? ` · ${item.public_trade_stream_error_type}` : ''}</span>}</div></article>)}
    </div>
    {health && !health.enabled && <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span><p>Collection is disabled. Set <code>WHALE_INTELLIGENCE_ENABLED=true</code> to enable public polling; no credentials are needed.</p></div>}
    {error && <div className="panel"><ErrorState title="Whale intelligence unavailable" detail={error} onRetry={reload} /></div>}
    <div className="whale-layout">
      <div className="whale-main">
        <div className="panel whale-filters" aria-label="Whale event filters">
          <label>Exchange<select value={exchange} onChange={(e) => { setExchange(e.target.value as WhaleExchange | ''); setOffset(0); }}><option value="">All exchanges</option><option value="hyperliquid">Hyperliquid</option><option value="lighter">Lighter</option></select></label>
          <label>Event type<select value={kind} onChange={(e) => { setKind(e.target.value as WhaleEventKind | ''); setOffset(0); }}><option value="">All activity</option><option value="trade">Executed trades</option><option value="position_increase">Position increases</option><option value="position_reduction">Position reductions</option><option value="liquidation">Liquidations</option></select></label>
          <label>Wallet<input value={walletFilter} onChange={(e) => { setWalletFilter(e.target.value); setOffset(0); }} placeholder="Wallet or account ID" /></label>
          <label>Instrument<input value={instrumentFilter} onChange={(e) => { setInstrumentFilter(e.target.value); setOffset(0); }} placeholder="e.g. BTC" /></label>
          <label className="whale-check"><input type="checkbox" checked={alertsOnly} onChange={(e) => { setAlertsOnly(e.target.checked); setOffset(0); }} /> Large activity alerts only</label>
        </div>
        <h2 className="whale-section-title">Activity history</h2>
        {loading ? <div className="panel"><LoadingState label="Loading whale activity" /></div> : !events.length ? <div className="panel"><EmptyState title="No matching activity" detail="Activity appears after an exchange update or when tracked accounts have qualifying events." /></div> : <div className="whale-event-list">{events.map((item) => <article className="panel whale-event" key={item.event_id}>
          <div className="whale-event-head"><div><strong>{item.instrument}</strong><span className="tag tone-muted">{item.exchange}</span><span className="tag tone-muted">{item.event_kind.replaceAll('_', ' ')}</span>{item.alert && <span className="tag tone-warn">Alert</span>}</div><time>{timestamp(item.occurred_at)}</time></div>
          <div className="whale-event-values"><span><small>Wallet</small><code>{item.wallet ?? 'Unavailable'}</code></span><span><small>Direction</small>{item.direction ?? 'Unspecified'}</span>{item.event_kind === 'position_increase' || item.event_kind === 'position_reduction' ? <><span><small>Signed position change</small>{item.position_change ?? 'Unavailable'}</span><span><small>Current position size</small>{item.position_size ?? 'Unavailable'}</span></> : <span><small>Executed size</small>{item.executed_size ?? 'Unavailable'}</span>}<span><small>Price</small>{item.price === null ? 'Unavailable' : item.price.toLocaleString()}</span><span><small>Executed trade notional</small>{money(item.notional_usd)}</span></div>
          <div className="whale-event-foot"><span>{item.quality.replaceAll('_', ' ')} · {item.source} · {item.repeat_count} matching wallet events</span>{item.source_reference && <code>{item.source_reference}</code>}</div>
        </article>)}</div>}
        {eventTotal > 100 && <nav className="pagination" aria-label="Whale event pages"><button className="button" disabled={offset === 0 || loading} onClick={() => setOffset((n) => Math.max(0, n - 100))}>← Previous</button><span>Page {Math.floor(offset / 100) + 1} of {Math.ceil(eventTotal / 100)}</span><button className="button" disabled={offset + 100 >= eventTotal || loading} onClick={() => setOffset((n) => n + 100)}>Next →</button></nav>}
        <p className="whale-note">Trade volume is not treated as an open position. Position changes are derived only from successive exchange-reported account snapshots. Labels identify tracked accounts only and make no claim about identity or insider status.</p>
      </div>
      <aside className="whale-side">
        <section className="panel"><div className="whale-panel-heading"><h2>Storage and retention</h2><span>{storage ? `${(storage.status.total_bytes / 1048576).toFixed(1)} MB` : 'Unavailable'}</span></div>
          {!storage ? <p className="whale-muted">Storage status is unavailable.</p> : <>
            <div className="whale-health-meta"><span>Database: {(storage.status.database_bytes / 1048576).toFixed(1)} MB</span><span>WAL: {(storage.status.wal_bytes / 1048576).toFixed(1)} MB</span><span>Events: {storage.status.event_count.toLocaleString()}</span><span>Summary buckets: {storage.status.summary_buckets.toLocaleString()}</span><span>Trade threshold: {money(storage.retention.min_trade_usd)}</span><span>Retention: {storage.retention.days} days</span><span>Pruning: {storage.retention.auto_prune ? 'Automatic (opt-in)' : 'Manual, dry-run only'}</span>{storage.status.over_cap && <span className="tag tone-warn">Over configured cap</span>}</div>
            <p className="whale-subnote">Smaller public trades are folded into hourly per-instrument summaries; no wallet addresses are kept for them. Cleanup never deletes automatically unless WHALE_AUTO_PRUNE=true; run the maintenance CLI with --confirm to back up, archive and delete.</p>
            {summaries.length > 0 && <div className="whale-summary-list">{summaries.slice(0, 8).map((item) => <div className="whale-position" key={`${item.exchange}:${item.instrument}:${item.bucket_start}`}><div><strong>{item.instrument} <i className="tone-muted">{item.exchange}</i></strong><small>{timestamp(item.bucket_start)} · {item.trade_count} trades</small></div><span>{money(item.notional_usd)}<small>largest {money(item.max_notional_usd)}</small></span></div>)}</div>}
          </>}
        </section>
        <section className="panel"><div className="whale-panel-heading"><h2>Verified open positions</h2><span>{positions.length}</span></div><p className="whale-subnote">Largest among the tracked accounts returned by public position APIs.</p>
          {!positions.length ? <p className="whale-muted">No verified positions are stored yet.</p> : <div className="whale-position-list">{positions.slice(0, 30).map((p) => <div className="whale-position" key={`${p.exchange}:${p.wallet}:${p.instrument}`}><div><strong>{p.instrument} <i className={p.direction}>{p.direction}</i></strong><small>{p.exchange} · {p.wallet}{(p.size_tier || p.tier || p.significance_tier) ? ` · ${p.size_tier || p.tier || p.significance_tier}` : ''}</small></div><span><small>NOTIONAL</small>{money(p.notional_usd)}<small>SIZE {p.size} units</small></span><span><small>LEVERAGE</small>{p.leverage === null ? 'Unavailable — position data not available.' : `${p.leverage}x`}</span><span><small>ESTIMATED MARGIN</small>{p.estimated_margin_usd === null ? 'Unavailable — position data not available.' : money(p.estimated_margin_usd)}</span><span><small>AS OF</small>{timestamp(p.observed_at)}</span></div>)}</div>}
        </section>
        <section className="panel"><div className="whale-panel-heading"><h2>Tracked wallets</h2><span>{wallets.length}</span></div>
          {auth?.user?.role === 'admin' && <form className="whale-wallet-form" onSubmit={(e) => void addWallet(e)}><select aria-label="Wallet exchange" value={newExchange} onChange={(e) => setNewExchange(e.target.value as WhaleExchange)}><option value="hyperliquid">Hyperliquid</option><option value="lighter">Lighter</option></select><input aria-label="Wallet address" value={newAddress} onChange={(e) => setNewAddress(e.target.value)} placeholder="Public address or account ID" required /><input aria-label="Wallet label" value={newLabel} onChange={(e) => setNewLabel(e.target.value)} placeholder="Optional label" maxLength={100} /><button className="button" disabled={saving}>Track account</button>{formError && <p role="alert" className="filter-validation">{formError}</p>}</form>}
          {!wallets.length ? <p className="whale-muted">No tracked accounts.</p> : <div className="whale-wallet-list">{wallets.map((w) => <div className="whale-wallet" key={w.wallet_id}><div><strong>{w.label || w.exchange}</strong><code>{w.address}</code></div><span className={w.active ? 'tone-good-text' : 'whale-muted'}>{w.active ? 'Active' : 'Paused'}</span>{auth?.user?.role === 'admin' && <button className="button button-subtle" onClick={() => void toggleWallet(w)}>{w.active ? 'Pause' : 'Resume'}</button>}</div>)}</div>}
        </section>
        <section className="panel"><div className="whale-panel-heading"><h2>On-demand wallet lookup</h2><span>{lookupPositions.length}</span></div>
          <form className="whale-wallet-form" onSubmit={(e) => void lookupWallet(e)}><select aria-label="Lookup exchange" value={lookupExchange} onChange={(e) => setLookupExchange(e.target.value as WhaleExchange)}><option value="hyperliquid">Hyperliquid</option><option value="lighter">Lighter</option></select><input aria-label="Lookup wallet address" value={lookupAddress} onChange={(e) => setLookupAddress(e.target.value)} placeholder="Wallet address or account ID" required /><button className="button" disabled={looking}>Look up</button>{lookupError && <p role="alert" className="filter-validation">{lookupError}</p>}</form>
          {!lookupPositions.length ? <p className="whale-muted">No positions returned.</p> : <div className="whale-position-list">{lookupPositions.map((p) => <div className="whale-position" key={`lookup:${p.exchange}:${p.wallet}:${p.instrument}`}><div><strong>{p.instrument} <i className={p.direction}>{p.direction}</i></strong><small>{p.exchange} · {p.wallet}{(p.size_tier || p.tier || p.significance_tier) ? ` · ${p.size_tier || p.tier || p.significance_tier}` : ''}</small></div><span><small>NOTIONAL</small>{money(p.notional_usd)}</span><span><small>AS OF</small>{timestamp(p.observed_at)}</span></div>)}</div>}
        </section>
      </aside>
    </div>
    {health?.last_error_type && <p className="whale-muted" role="status">Latest collection setup/update status: {health.last_error_type}</p>}
  </section>;
}
