import { useCallback, useEffect, useState } from 'react';
import { api } from '../api/client';
import type { PerpCandidateAssessment, PerpCompareResponse, PerpContractDetail, PerpFeatureRow, PerpMoversResponse, PerpProviderHealth } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { GuestMarketOverview } from '../components/GuestMarketOverview';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

const TABS: { key: string; label: string }[] = [
  { key: 'gainers', label: 'Gainers' },
  { key: 'losers', label: 'Losers' },
  { key: 'unusual', label: 'Unusual movers' },
  { key: 'volume_expansion', label: 'Volume expansion' },
  { key: 'oi_expansion', label: 'OI expansion' },
  { key: 'funding_extremes', label: 'Funding extremes' },
  { key: 'liquidations', label: 'Liquidations' },
];

const number = (value: number | null | undefined, digits = 2) =>
  value === null || value === undefined ? '—' : value.toLocaleString(undefined, { maximumFractionDigits: digits });
const percent = (value: number | null | undefined) =>
  value === null || value === undefined ? '—' : `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`;
const compact = (value: number | null | undefined) =>
  value === null || value === undefined ? '—' : new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 }).format(value);
const ratio = (value: number | null | undefined) => value === null || value === undefined ? '—' : `${value.toFixed(2)}x`;
const funding = (value: number | null | undefined) => value === null || value === undefined ? '—' : `${(value * 100).toFixed(4)}%`;

const record = (value: unknown): Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
const numeric = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) ? value : null;
const text = (value: unknown): string | null =>
  typeof value === 'string' && value.length > 0 ? value : null;
const levels = (value: unknown): number[] =>
  Array.isArray(value) ? value.filter((item): item is number => typeof item === 'number' && Number.isFinite(item)) : [];

const price = (value: number | null | undefined) =>
  value === null || value === undefined ? 'Not available' : value.toLocaleString(undefined, { maximumFractionDigits: 8 });

function LiquidityAnalysis({ assessment }: { assessment: PerpCandidateAssessment }) {
  const zones = assessment.liquidity_zones;
  if (Object.keys(zones).length === 0) {
    return <p className="whale-muted">No liquidity analysis was supplied for this assessment.</p>;
  }
  const historical = record(zones.historical);
  const observable = record(zones.current_observable);
  const orderbook = Object.keys(record(zones.current_orderbook)).length > 0
    ? record(zones.current_orderbook) : record(observable.order_book);
  const clustersRaw = zones.current_liquidation_clusters ?? observable.liquidation_clusters;
  const clusters = Array.isArray(clustersRaw) ? clustersRaw.map(record) : [];
  const events = Array.isArray(historical.recent_events) ? historical.recent_events.map(record) : [];
  const equalHighs = levels(historical.equal_highs);
  const equalLows = levels(historical.equal_lows);
  const nearestAbove = numeric(historical.nearest_liquidity_above);
  const nearestBelow = numeric(historical.nearest_liquidity_below);
  const historicalNote = text(historical.note);
  const observableNote = text(observable.note);
  const hasOrderbook = Object.keys(orderbook).length > 0;
  return <div>
    <div className="prediction-levels">
      <div><dt>Equal highs</dt><dd>{equalHighs.length > 0 ? equalHighs.map((value) => price(value)).join(', ') : 'None measured'}</dd></div>
      <div><dt>Equal lows</dt><dd>{equalLows.length > 0 ? equalLows.map((value) => price(value)).join(', ') : 'None measured'}</dd></div>
      <div><dt>Nearest liquidity above</dt><dd>{price(nearestAbove)}</dd></div>
      <div><dt>Nearest liquidity below</dt><dd>{price(nearestBelow)}</dd></div>
    </div>
    {events.length > 0 && <p className="panel-footnote">Recent liquidity events: {events.map((event) =>
      `${text(event.kind) ?? 'event'} at ${price(numeric(event.level))} (${numeric(event.bars_ago) ?? '—'} bars ago)`).join('; ')}.</p>}
    {historicalNote && <p className="panel-footnote">{historicalNote}</p>}
    <h4>Current observable liquidity</h4>
    {hasOrderbook ? <div className="prediction-levels">
      <div><dt>Spread</dt><dd>{numeric(orderbook.spread_bps) === null ? 'Not available' : `${number(numeric(orderbook.spread_bps), 2)} bps`}</dd></div>
      <div><dt>Bid depth</dt><dd>{compact(numeric(orderbook.bid_depth_usd))}</dd></div>
      <div><dt>Ask depth</dt><dd>{compact(numeric(orderbook.ask_depth_usd))}</dd></div>
      <div><dt>Imbalance</dt><dd>{number(numeric(orderbook.imbalance), 3)}</dd></div>
    </div> : <p className="whale-muted">Current order-book depth is not available.</p>}
    {clusters.length > 0 ? <p className="panel-footnote">Current observable liquidation clusters: {clusters.map((cluster) =>
      `${text(cluster.side) ?? 'side unknown'} at ${price(numeric(cluster.price))}`).join('; ')}.</p>
      : <p className="whale-muted">No current observable liquidation clusters were supplied.</p>}
    {observableNote && <p className="panel-footnote">{observableNote}</p>}
  </div>;
}

function CandidatePanel({ assessment }: { assessment: PerpCandidateAssessment }) {
  const directionTone = assessment.direction === 'LONG' ? 'tone-good'
    : assessment.direction === 'SHORT' ? 'tone-warn' : 'tone-muted';
  const hasPlan = assessment.direction !== 'WAIT';
  const leverage = assessment.leverage;
  const liquidation = assessment.liquidation;
  const costs = assessment.costs;
  const loss = assessment.loss_at_stop;
  const rewardRisk = assessment.reward_risk;
  const explanation = assessment.explanation;
  const hasLeverage = numeric(leverage.recommended) !== null || numeric(leverage.position_size) !== null
    || numeric(leverage.notional_exposure) !== null || assessment.margin_requirement !== null;
  const hasLiquidation = numeric(liquidation.mark_price_liquidation_estimate) !== null
    || numeric(liquidation.liquidation_move_percent) !== null
    || typeof liquidation.stop_inside_safe_liquidation_buffer === 'boolean';
  const hasCosts = Object.values(costs).some((value) => value !== null && value !== undefined);
  const hasLoss = Object.values(loss).some((value) => value !== null && value !== undefined);
  return <div className="panel">
    <div className="panel-heading">
      <h2>Candidate assessment <span className={`tag ${directionTone}`}>{assessment.direction}</span></h2>
      <span>{assessment.contract_id} · confidence: {assessment.confidence}</span>
    </div>
    <p className="panel-footnote"><strong>{assessment.research_only ? 'Research only. ' : ''}</strong>{assessment.disclaimer}</p>
    <p>{assessment.reason}</p>
    {assessment.missing_data_warnings.length > 0
      ? <div className="risk-warnings"><small>Missing data and warnings</small>
        <ul>{assessment.missing_data_warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul></div>
      : <p className="whale-muted">No missing-data warnings were reported.</p>}

    <h3>Evidence</h3>
    {explanation ? <>
      <p><strong>Catalyst status:</strong> {explanation.catalyst_text} ({explanation.catalyst_status})</p>
      <h4>Measured evidence</h4>
      {explanation.measured_evidence.length > 0
        ? <ul>{explanation.measured_evidence.map((item) => <li key={item}>{item}</li>)}</ul>
        : <p className="whale-muted">No measured evidence items were supplied.</p>}
      <h4>Interpretation</h4>
      {explanation.interpretation.length > 0
        ? <ul>{explanation.interpretation.map((item) => <li key={item}>{item}</li>)}</ul>
        : <p className="whale-muted">No interpretation items were supplied.</p>}
      {explanation.data_warnings.length > 0 && <p className="panel-footnote">Explanation data warnings: {explanation.data_warnings.join(', ')}</p>}
      {explanation.catalyst_references.length > 0
        ? <ul>{explanation.catalyst_references.map((reference, index) => <li key={index}>
          {reference.source}: {reference.title} ({reference.reference})</li>)}</ul>
        : <p className="whale-muted">No verified catalyst references were supplied.</p>}
    </> : <p className="whale-muted">Movement explanation is not available.</p>}

    <h3>Liquidity analysis</h3>
    <LiquidityAnalysis assessment={assessment} />

    <h3>Trade levels</h3>
    {hasPlan ? <>
      <div className="prediction-levels">
        <div><dt>Potential entry range</dt><dd>{price(assessment.entry_low)} – {price(assessment.entry_high)}</dd></div>
        <div><dt>Stop-loss</dt><dd>{price(assessment.stop_loss)}</dd></div>
        <div><dt>Stop anchor</dt><dd>{price(assessment.stop_anchor)}</dd></div>
        <div><dt>Structural invalidation</dt><dd>{assessment.structural_invalidation ?? 'Not supplied'}</dd></div>
      </div>
      {assessment.targets.length > 0 ? <div className="table-scroll"><table className="admin-table">
        <thead><tr><th>Target</th><th>Price</th><th>Source</th><th>Gross R/R</th><th>Net R/R</th>
          <th>Underlying move</th><th>Net return on margin</th><th>Est. net profit</th></tr></thead>
        <tbody>{assessment.targets.map((target) => <tr key={target.label}>
          <td><strong>{target.label}</strong></td>
          <td>{price(target.price)}</td>
          <td>{target.source ?? 'Not supplied'}</td>
          <td>{target.gross_reward_risk === null ? 'Not available' : `${ratio(target.gross_reward_risk)}`}</td>
          <td>{target.net_reward_risk === null ? 'Not available' : `${ratio(target.net_reward_risk)}`}</td>
          <td>{percent(target.underlying_move_percent)}</td>
          <td>{target.net_return_on_margin_percent === null || target.net_return_on_margin_percent === undefined
            ? 'Not calculated' : percent(target.net_return_on_margin_percent)}</td>
          <td>{target.estimated_net_profit === null || target.estimated_net_profit === undefined
            ? 'Not calculated' : number(target.estimated_net_profit, 2)}</td>
        </tr>)}</tbody>
      </table></div> : <p className="whale-muted">No targets were supplied.</p>}
      <p className="panel-footnote">
        Risk/reward — TP1 gross {ratio(rewardRisk.tp1_gross ?? null)}, net {ratio(rewardRisk.tp1_net ?? null)};
        {' '}TP2 gross {ratio(rewardRisk.tp2_gross ?? null)}, net {ratio(rewardRisk.tp2_net ?? null)};
        {' '}TP3 gross {ratio(rewardRisk.tp3_gross ?? null)}, net {ratio(rewardRisk.tp3_net ?? null)}.
        {numeric(rewardRisk.minimum_initial_gate_net) !== null && ` Initial gate: ${ratio(numeric(rewardRisk.minimum_initial_gate_net))} net.`}
      </p>
    </> : <p className="whale-muted">No entry, stop-loss or targets were produced for this WAIT assessment.</p>}

    <h3>Leverage, margin and liquidation</h3>
    {hasLeverage ? <>
      <div className="prediction-levels">
        <div><dt>Recommended leverage</dt><dd>{numeric(leverage.recommended) === null ? 'Not calculated' : `${numeric(leverage.recommended)}x`}</dd></div>
        <div><dt>Position size</dt><dd>{number(numeric(leverage.position_size), 8)}</dd></div>
        <div><dt>Notional exposure</dt><dd>{compact(numeric(leverage.notional_exposure))}</dd></div>
        <div><dt>Margin requirement</dt><dd>{number(assessment.margin_requirement, 2)}</dd></div>
        <div><dt>Max safe leverage for stop</dt><dd>{numeric(leverage.max_safe_leverage_for_stop) === null ? 'Not available' : `${numeric(leverage.max_safe_leverage_for_stop)}x`}</dd></div>
        <div><dt>Contract max leverage</dt><dd>{numeric(leverage.contract_max_leverage) === null ? 'Not available' : `${numeric(leverage.contract_max_leverage)}x`}</dd></div>
      </div>
      {text(leverage.calculation) && <p className="panel-footnote">{text(leverage.calculation)}</p>}
    </> : <p className="whale-muted">Leverage and margin sizing were not calculated for this assessment.</p>}
    {hasLiquidation ? <div className="prediction-levels">
      <div><dt>Estimated mark-price liquidation</dt><dd>{price(numeric(liquidation.mark_price_liquidation_estimate))}</dd></div>
      <div><dt>Liquidation move</dt><dd>{percent(numeric(liquidation.liquidation_move_percent))}</dd></div>
      <div><dt>Stop distance</dt><dd>{percent(numeric(liquidation.stop_distance_percent))}</dd></div>
      <div><dt>Buffer beyond stop</dt><dd>{percent(numeric(liquidation.buffer_beyond_stop_percent_of_price))}</dd></div>
      <div><dt>Stop inside safe liquidation buffer</dt><dd>{liquidation.stop_inside_safe_liquidation_buffer === true ? 'Yes' : liquidation.stop_inside_safe_liquidation_buffer === false ? 'No' : 'Not available'}</dd></div>
    </div> : <p className="whale-muted">Liquidation metrics are not available for this assessment.</p>}
    {text(liquidation.formula) && <p className="panel-footnote">{text(liquidation.formula)}. {text(liquidation.note) ?? ''}</p>}
    {hasLoss && <p className="panel-footnote">Estimated loss at stop: {number(numeric(loss.estimated_amount), 2)}
      {' '}({percent(numeric(loss.percent_of_account_equity))} of account equity, {percent(numeric(loss.percent_of_margin))} of margin).
      {text(loss.note) ? ` ${text(loss.note)}` : ''}</p>}
    {hasCosts && <p className="panel-footnote">Estimated costs: fee {number(numeric(costs.fee_bps_per_side), 2)} bps/side,
      slippage {number(numeric(costs.slippage_bps_per_side), 2)} bps/side, spread {number(numeric(costs.spread_bps), 2)} bps,
      total round-trip cost rate {number(numeric(costs.total_round_trip_cost_rate), 6)}.
      {text(costs.note) ? ` ${text(costs.note)}` : ''}</p>}
  </div>;
}

export function PerpetualsPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [movers, setMovers] = useState<PerpMoversResponse | null>(null);
  const [providers, setProviders] = useState<PerpProviderHealth[]>([]);
  const [compare, setCompare] = useState<PerpCompareResponse | null>(null);
  const [tab, setTab] = useState('gainers');
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<PerpContractDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [candidate, setCandidate] = useState<PerpCandidateAssessment | null>(null);
  const [candidateLoading, setCandidateLoading] = useState(false);
  const [candidateError, setCandidateError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);

  const reload = useCallback(() => setRefresh((value) => value + 1), []);
  useEffect(() => {
    if (guest) { setLoading(false); return; }
    let active = true;
    setLoading(true); setError(null);
    Promise.all([api.perpMovers(20), api.perpExchanges(), api.perpCompare()])
      .then(([m, e, c]) => {
        if (!active) return;
        setMovers(m); setProviders(e.items); setCompare(c);
      })
      .catch((reason: unknown) => {
        if (active) setError(reason instanceof Error ? reason.message : 'Perpetual discovery could not be loaded.');
      })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [guest, refresh]);

  useEffect(() => {
    if (guest || !selected) {
      setDetail(null); setCandidate(null); setCandidateError(null);
      return;
    }
    let active = true;
    setDetailLoading(true); setCandidateLoading(true); setCandidateError(null);
    api.perpContractDetail(selected)
      .then((value) => { if (active) setDetail(value); })
      .catch(() => { if (active) setDetail(null); })
      .finally(() => { if (active) setDetailLoading(false); });
    api.perpCandidate(selected)
      .then((value) => { if (active) setCandidate(value); })
      .catch((reason: unknown) => {
        if (active) {
          setCandidate(null);
          setCandidateError(reason instanceof Error ? reason.message : 'Candidate assessment could not be loaded.');
        }
      })
      .finally(() => { if (active) setCandidateLoading(false); });
    return () => { active = false; };
  }, [guest, selected]);

  if (guest) return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">PERPETUAL FUTURES INTELLIGENCE <span className="eyebrow-line" /></span>
        <h1>Perpetual discovery</h1>
        <p>Dynamic opportunities across Binance, Bybit, OKX and Hyperliquid public perpetual markets. Research context only, not trade signals.</p></div>
    </div>
    <GuestMarketOverview />
    <GuestLock title="Sign in or create an account to unlock perpetual analytics."
      detail="Funding, open interest, liquidation metrics, exchange comparison, contract detail and candidate assessment are available to signed-in members with an active trial or subscription. Public market overview remains visible." />
  </section>;

  const rows: PerpFeatureRow[] = movers?.rankings[tab] ?? [];
  const comparableGroups = (compare?.groups ?? []).filter((group) => group.comparable)
    .sort((a, b) => Math.abs(b.max_divergence_pct ?? 0) - Math.abs(a.max_divergence_pct ?? 0)).slice(0, 12);

  return <section className="page-content">
    <div className="page-heading">
      <div><span className="eyebrow">PERPETUAL FUTURES INTELLIGENCE <span className="eyebrow-line" /></span>
        <h1>Perpetual discovery</h1>
        <p>Dynamic opportunities across Binance, Bybit, OKX and Hyperliquid public perpetual markets. Research context only, not trade signals.</p></div>
      <div className="heading-actions"><button className="button button-refresh" onClick={reload} disabled={loading}>↻ Refresh</button></div>
    </div>
    <div className="dashboard-disclaimer"><span className="disclaimer-icon">ⓘ</span>
      <p>Read-only public market data. Liquidity, spread and freshness filters are research defaults and can be configured. No guaranteed profit or liquidation avoidance.</p></div>
    {error && <div className="panel"><ErrorState title="Perpetual discovery unavailable" detail={error} onRetry={reload} /></div>}
    {loading && !movers ? <div className="panel"><LoadingState label="Discovering perpetual contracts" /></div> : <>
      <div className="panel">
        <div className="panel-heading"><h2>Provider health</h2><span>{providers.length} exchanges</span></div>
        <div className="whale-status-grid">
          {providers.map((item) => <article className="panel whale-health" key={item.exchange}>
            <div className="whale-health-title"><strong>{item.exchange}</strong>
              <span className={`tag ${item.availability === 'available' ? 'tone-good' : item.availability === 'not_checked' ? 'tone-muted' : 'tone-warn'}`}>{item.availability.replaceAll('_', ' ')}</span></div>
            <div className="whale-health-meta"><span>{item.requests} requests</span><span>{item.cache_hits} cache hits</span><span>{item.coalesced} deduplicated</span><span>{item.rate_limited} rate-limited</span></div>
            {item.limitations.length > 0 && <p className="whale-subnote">{item.limitations[0]}</p>}
          </article>)}
        </div>
      </div>
      {movers && <div className="panel signal-filters" aria-label="Perpetual movers">
        <div className="panel-heading"><h2>Dynamic rankings</h2>
          <span>{Object.entries(movers.counts).map(([key, value]) => `${key.replaceAll('_', ' ')}: ${value}`).join(' · ')}</span></div>
        <div className="heading-actions" role="tablist" aria-label="Ranking categories">
          {TABS.map((item) => <button key={item.key} role="tab" aria-selected={tab === item.key}
            className={`button${tab === item.key ? '' : ' button-subtle'}`} onClick={() => setTab(item.key)}>{item.label}</button>)}
        </div>
        {rows.length === 0 ? <EmptyState title="No qualifying contracts in this category"
          detail="Contracts need verified order-book depth, spread, candle history and freshness before ranking. No contract is forced into the list." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th>Contract</th><th>Price</th><th>24h</th><th>24h volume</th><th>Vol x</th><th>OI x</th><th>Funding 8h</th><th>Spread</th><th>Rank</th></tr></thead>
            <tbody>{rows.map((row) => <tr key={row.contract_id} onClick={() => setSelected(row.contract_id)} style={{ cursor: 'pointer' }}>
              <td><strong>{row.underlying}</strong> <span className="tag tone-muted">{row.exchange}</span><br /><small>{row.native_symbol} · {row.quote_currency} · {row.margin_type}</small></td>
              <td>{number(row.last_price ?? row.mark_price, 6)}</td>
              <td>{percent(row.price_change_24h_percent)}</td>
              <td>{compact(row.quote_volume_24h)}</td>
              <td>{ratio(row.volume_expansion_ratio)}</td>
              <td>{ratio(row.oi_change_ratio)}</td>
              <td>{funding(row.funding_rate_8h)}</td>
              <td>{row.spread_bps === null ? '—' : `${row.spread_bps.toFixed(1)} bps`}</td>
              <td>{row.rank_score === null ? '—' : row.rank_score.toFixed(2)}</td>
            </tr>)}</tbody>
          </table></div>}
        <p className="panel-footnote">Rank score combines up to six features: 24h change, volume expansion, open-interest expansion, liquidation activity, funding extreme and cross-exchange divergence. Missing features are not filled with zero.</p>
      </div>}
      <div className="panel">
        <div className="panel-heading"><h2>Cross-exchange comparison</h2><span>{comparableGroups.length} comparable groups</span></div>
        {comparableGroups.length === 0 ? <EmptyState title="No comparable cross-exchange groups"
          detail="Comparison needs the same underlying on at least two exchanges, linear perpetual contracts and fresh timestamps within the configured skew limit." /> :
          <div className="table-scroll"><table className="admin-table">
            <thead><tr><th>Underlying</th><th>Median price</th><th>Max divergence</th><th>Timestamp skew</th><th>Venues</th></tr></thead>
            <tbody>{comparableGroups.map((group) => <tr key={group.underlying}>
              <td><strong>{group.underlying}</strong></td>
              <td>{number(group.median_price, 6)}</td>
              <td>{percent(group.max_divergence_pct)}</td>
              <td>{group.timestamp_skew_seconds === null ? '—' : `${group.timestamp_skew_seconds.toFixed(1)}s`}</td>
              <td>{group.prices.map((price) => `${price.exchange} ${number(price.price, 4)} (${price.quote_currency}${price.funding_interval_hours ? `, ${price.funding_interval_hours}h funding` : ''})`).join(' · ')}</td>
            </tr>)}</tbody>
          </table></div>}
      </div>
      {selected && <div className="panel">
        <div className="panel-heading"><h2>Contract detail</h2><span>{selected}</span></div>
        {detailLoading ? <LoadingState label="Loading contract metrics" /> : !detail ? <p className="whale-muted">Contract detail is unavailable.</p> : <>
          <p><span className={`tag ${detail.eligibility.eligible ? 'tone-good' : 'tone-warn'}`}>{detail.eligibility.eligible ? 'eligible' : 'not eligible'}</span>{detail.eligibility.reasons.map((reason) => ` ${reason}`)}</p>
          {detail.explanation && <>
            <h3>Movement explanation</h3>
            <p><strong>Catalyst:</strong> {detail.explanation.catalyst_text}</p>
            <h4>Measured evidence</h4><ul>{detail.explanation.measured_evidence.map((item) => <li key={item}>{item}</li>)}</ul>
            <h4>Interpretation</h4><ul>{detail.explanation.interpretation.map((item) => <li key={item}>{item}</li>)}</ul>
            {detail.explanation.data_warnings.length > 0 && <p className="whale-muted">Data warnings: {detail.explanation.data_warnings.join(', ')}</p>}
          </>}
          <p className="panel-footnote">Limitations: {detail.limitations.join(' ')}</p>
        </>}
      </div>}
      {selected && <div>
        {candidateLoading ? <div className="panel"><LoadingState label="Assessing candidate setup" /></div>
          : candidateError ? <div className="panel"><ErrorState title="Candidate assessment unavailable" detail={candidateError} /></div>
            : candidate ? <CandidatePanel assessment={candidate} />
              : <div className="panel"><p className="whale-muted">Candidate assessment is unavailable.</p></div>}
      </div>}
    </>}
  </section>;
}
