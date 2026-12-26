import { useCallback, useEffect, useMemo, useState } from 'react';
import { ApiError, api } from '../api/client';
import type { HorizonDirection, HorizonHistory, HorizonKey, HorizonOverview, HorizonPrediction, MarketPrediction, PredictionDirection, PredictionOverview, PredictionPerformance } from '../api/contracts';
import { useOptionalAuth } from '../auth/AuthContext';
import { GuestLock } from '../components/GuestPanel';
import { EmptyState, ErrorState, LoadingState } from '../components/States';

type OverviewState =
  | { status: 'loading' }
  | { status: 'ready'; data: PredictionOverview }
  | { status: 'error'; error: unknown };

type HorizonState =
  | { status: 'loading' }
  | { status: 'ready'; data: HorizonOverview }
  | { status: 'error'; error: unknown };

type PerformanceState =
  | { status: 'loading' }
  | { status: 'ready'; data: PredictionPerformance }
  | { status: 'error'; error: unknown };

type HistoryState =
  | { status: 'loading' }
  | { status: 'ready'; data: HorizonHistory }
  | { status: 'error'; error: unknown };

// Predictions only change after a completed 15m candle, so a frequent poll would
// spend provider budget for nothing. Relative ages tick every 15s.
const REFRESH_MS = 300_000;

function formatPrice(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 8 }).format(value);
}

function formatAge(iso: string | null | undefined, now: number) {
  if (!iso) return 'unknown';
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return 'unknown';
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86_400) return `${(seconds / 3600).toFixed(1)}h ago`;
  return `${(seconds / 86_400).toFixed(1)}d ago`;
}

function formatTimestamp(iso: string | null | undefined) {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return `${new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date)} UTC`;
}

function directionTone(direction: PredictionDirection) {
  return direction === 'UP' ? 'tone-up' : direction === 'DOWN' ? 'tone-down' : 'tone-flat';
}

function horizonTone(direction: HorizonDirection) {
  if (direction === 'BULLISH') return 'tone-up';
  if (direction === 'BEARISH') return 'tone-down';
  if (direction === 'UNCERTAIN') return 'tone-uncertain';
  return 'tone-flat';
}

function HorizonBadge({ prediction }: { prediction: HorizonPrediction }) {
  return <span className={`prediction-badge ${horizonTone(prediction.direction)}`}>
    <strong>{prediction.direction}</strong>
    <small>{(prediction.structural_score * 100).toFixed(0)}/100</small>
  </span>;
}

function horizonStateLabel(prediction: HorizonPrediction, now: number) {
  if (prediction.status === 'evaluated') {
    const realized = prediction.outcome_direction ?? 'UNKNOWN';
    const result = prediction.correct === null ? 'no directional score (UNCERTAIN)'
      : prediction.correct ? 'correct' : 'incorrect';
    const move = prediction.outcome_return_pct === null ? '' : ` · ${prediction.outcome_return_pct.toFixed(2)}%`;
    return `${realized}${move} · ${result}`;
  }
  if (prediction.status === 'unavailable') return 'Outcome data unavailable';
  const maturity = Date.parse(prediction.matures_at);
  if (Number.isFinite(maturity) && maturity <= now) return 'Matured — awaiting the outcome candle';
  return `Matures ${formatTimestamp(prediction.matures_at)}`;
}

function DirectionBadge({ direction, label }: { direction: PredictionDirection; label?: string }) {
  return <span className={`prediction-badge ${directionTone(direction)}`}>
    {label && <small>{label}</small>}
    <strong>{direction}</strong>
  </span>;
}

function StateBar({ value, max, tone }: { value: number; max: number; tone: string }) {
  const percent = max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0;
  return <span className="prediction-bar" role="presentation">
    <span className={`prediction-bar-fill ${tone}`} style={{ width: `${percent}%` }} />
  </span>;
}

function PredictionCard({ prediction, featured, now }: {
  prediction: MarketPrediction; featured: boolean; now: number;
}) {
  const change = prediction.change_24h_percent;
  const priceTone = change === null || change === undefined ? '' : change >= 0 ? 'chart-up' : 'chart-down';
  const validity = Date.parse(prediction.expires_at);
  const expired = Number.isFinite(validity) && validity < now;
  const crossCheck = prediction.cross_check;
  const range = prediction.expected_range;

  return <article className={`panel prediction-card${featured ? ' is-featured' : ''}`}>
    <header className="prediction-card-head">
      <div>
        <span className="eyebrow">{prediction.asset_name ?? prediction.symbol}</span>
        <h2>{prediction.symbol}</h2>
      </div>
      <DirectionBadge direction={prediction.direction} />
    </header>

    <div className="prediction-price-row">
      <span className="prediction-price">{formatPrice(prediction.price)}</span>
      <span className={`prediction-change ${priceTone}`}>
        {change === null || change === undefined
          ? '24h change unavailable'
          : `${change > 0 ? '+' : ''}${change.toFixed(2)}% 24h`}
      </span>
    </div>

    <div className="prediction-timeframes">
      <span><small>15 MIN</small><DirectionBadge direction={prediction.prediction_15m} /></span>
      <span><small>1 HOUR</small><DirectionBadge direction={prediction.prediction_1h} /></span>
      <span><small>4 HOUR</small><DirectionBadge direction={prediction.trend_4h} /></span>
    </div>

    <div className="prediction-confidence">
      <div className="prediction-metric-head">
        <small>CONFIDENCE</small>
        <strong>{(prediction.confidence * 100).toFixed(0)}%</strong>
      </div>
      <StateBar value={prediction.confidence} max={1} tone="prediction-bar-confidence" />
      <p className="prediction-method">{prediction.confidence_method}</p>
    </div>

    <div className="prediction-metrics">
      <span>
        <small>MOMENTUM</small>
        <strong>{prediction.momentum_strength.toFixed(0)}<em>/100</em></strong>
        <StateBar value={prediction.momentum_strength} max={100} tone="prediction-bar-momentum" />
      </span>
      <span>
        <small>REVERSAL RISK</small>
        <strong>{(prediction.reversal_risk * 100).toFixed(0)}%</strong>
        <StateBar value={prediction.reversal_risk} max={1} tone="prediction-bar-risk" />
      </span>
    </div>

    <dl className="prediction-levels">
      <div><dt>Support</dt><dd>{formatPrice(prediction.support)}</dd></div>
      <div><dt>Resistance</dt><dd>{formatPrice(prediction.resistance)}</dd></div>
      <div><dt>Expected range</dt><dd>{range ? `${formatPrice(range.low)} – ${formatPrice(range.high)}` : 'Not statistically supported'}</dd></div>
    </dl>
    {range && <p className="prediction-method">{range.basis}</p>}

    <div className="prediction-scenarios">
      <p><strong>Bull case</strong> {prediction.bullish_scenario}</p>
      <p><strong>Bear case</strong> {prediction.bearish_scenario}</p>
    </div>

    <footer className="prediction-card-foot">
      <span>
        <small>DATA AS OF</small>
        {formatTimestamp(prediction.candle_close)} · {formatAge(prediction.candle_close, now)}
      </span>
      <span>
        <small>UPDATED</small>
        {formatTimestamp(prediction.generated_at)} · {formatAge(prediction.generated_at, now)}
      </span>
      <span>
        <small>VALIDITY</small>
        {expired ? 'Expired — awaiting next completed 15m candle' : `Until ${formatTimestamp(prediction.expires_at)}`}
      </span>
      <span>
        <small>SOURCES</small>
        {Object.entries(prediction.data_sources).map(([frame, source]) => `${frame}:${source.replaceAll('_', ' ')}`).join(' · ') || '—'}
      </span>
      {crossCheck && <span>
        <small>COINGECKO CROSS-CHECK</small>
        {formatPrice(crossCheck.price)} · {crossCheck.discrepancy_percent.toFixed(3)}% apart · {crossCheck.consistent ? 'consistent' : 'divergent'}
      </span>}
    </footer>
  </article>;
}

function errorCopy(error: unknown): { title: string; detail: string } {
  if (error instanceof ApiError) {
    if (error.status === 401) return { title: 'Session expired', detail: 'Your session ended. Sign in again to load market predictions.' };
    if (error.status === 403) return { title: 'Access denied', detail: 'This account is not permitted to read market predictions.' };
    if (error.kind === 'timeout') return { title: 'Prediction request timed out', detail: 'The prediction service took too long to answer. Try again in a moment.' };
    if (error.kind === 'offline') return { title: 'Prediction service offline', detail: 'The API could not be reached. Check the connection and try again.' };
    if (error.kind === 'invalid_response') return { title: 'Unexpected prediction data', detail: 'The API response did not match the prediction contract, so nothing was displayed.' };
    return { title: 'Could not load predictions', detail: error.message };
  }
  return { title: 'Could not load predictions', detail: error instanceof Error ? error.message : 'The prediction service could not be reached.' };
}

export function PredictionsPage() {
  const auth = useOptionalAuth();
  const guest = auth !== null && !auth.user;
  const [state, setState] = useState<OverviewState>({ status: 'loading' });
  const [horizonState, setHorizonState] = useState<HorizonState>({ status: 'loading' });
  const [performanceState, setPerformanceState] = useState<PerformanceState>({ status: 'loading' });
  const [historyState, setHistoryState] = useState<HistoryState>({ status: 'loading' });
  const [reloadToken, setReloadToken] = useState(0);
  const [now, setNow] = useState(() => Date.now());

  const reload = useCallback(() => setReloadToken((value) => value + 1), []);

  useEffect(() => {
    if (guest) return;
    const controller = new AbortController();
    setState({ status: 'loading' });
    void api.predictions({ signal: controller.signal })
      .then((data) => { if (!controller.signal.aborted) setState({ status: 'ready', data }); })
      .catch((error: unknown) => {
        if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
        setState({ status: 'error', error });
      });
    // The horizon panels are additive: their failure never hides the 15m analysis.
    if (typeof api.horizonPredictions === 'function') {
      void api.horizonPredictions({ signal: controller.signal })
        .then((data) => { if (!controller.signal.aborted) setHorizonState({ status: 'ready', data }); })
        .catch((error: unknown) => {
          if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
          setHorizonState({ status: 'error', error });
        });
    }
    if (typeof api.predictionPerformance === 'function') {
      void api.predictionPerformance({}, { signal: controller.signal })
        .then((data) => { if (!controller.signal.aborted) setPerformanceState({ status: 'ready', data }); })
        .catch((error: unknown) => {
          if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
          setPerformanceState({ status: 'error', error });
        });
    }
    if (typeof api.predictionHorizonHistory === 'function') {
      void api.predictionHorizonHistory({ limit: 30 }, { signal: controller.signal })
        .then((data) => { if (!controller.signal.aborted) setHistoryState({ status: 'ready', data }); })
        .catch((error: unknown) => {
          if (controller.signal.aborted || (error instanceof ApiError && error.kind === 'aborted')) return;
          setHistoryState({ status: 'error', error });
        });
    }
    return () => controller.abort();
  }, [guest, reloadToken]);

  // Keep relative ages honest and refresh on the 15m candle cadence.
  useEffect(() => {
    const tick = window.setInterval(() => setNow(Date.now()), 15_000);
    const refresh = window.setInterval(() => setReloadToken((value) => value + 1), REFRESH_MS);
    return () => { window.clearInterval(tick); window.clearInterval(refresh); };
  }, []);

  const data = state.status === 'ready' ? state.data : null;
  const benchmarks = useMemo(() => {
    if (!data) return [];
    const bySymbol = new Map(data.items.map((item) => [item.symbol, item]));
    return data.benchmarks.map((symbol) => bySymbol.get(symbol)).filter((item): item is MarketPrediction => Boolean(item));
  }, [data]);
  const others = useMemo(() => {
    if (!data) return [];
    const benchmarkSet = new Set(data.benchmarks);
    return data.items.filter((item) => !benchmarkSet.has(item.symbol));
  }, [data]);

  const horizonData = horizonState.status === 'ready' ? horizonState.data : null;
  const performance = performanceState.status === 'ready' ? performanceState.data.overall : null;
  const historyData = historyState.status === 'ready' ? historyState.data : null;
  const horizonGroups = useMemo(() => {
    if (!horizonData) return [];
    const groups = new Map<string, Partial<Record<HorizonKey, HorizonPrediction>>>();
    for (const item of horizonData.items) {
      const group = groups.get(item.symbol) ?? {};
      group[item.horizon] = item;
      groups.set(item.symbol, group);
    }
    const benchmarkOrder = new Map(horizonData.benchmarks.map((symbol, index) => [symbol, index]));
    return [...groups.entries()].sort((a, b) => {
      const aRank = benchmarkOrder.get(a[0]);
      const bRank = benchmarkOrder.get(b[0]);
      if (aRank !== undefined || bRank !== undefined) {
        return (aRank ?? Number.MAX_SAFE_INTEGER) - (bRank ?? Number.MAX_SAFE_INTEGER);
      }
      return a[0].localeCompare(b[0]);
    });
  }, [horizonData]);

  const factorRows = useMemo(() => {
    if (!horizonData) return [];
    const benchmarkSet = new Set(horizonData.benchmarks);
    const order = new Map(horizonData.benchmarks.map((symbol, index) => [symbol, index]));
    return horizonData.items
      .filter((item) => benchmarkSet.has(item.symbol))
      .sort((a, b) => ((order.get(a.symbol) ?? 99) - (order.get(b.symbol) ?? 99))
        || (['1h', '4h', '24h'].indexOf(a.horizon) - ['1h', '4h', '24h'].indexOf(b.horizon)));
  }, [horizonData]);

  const symbolRows = useMemo(() => {
    if (!performance?.by_symbol) return [];
    return Object.entries(performance.by_symbol);
  }, [performance]);

  const classRows = useMemo(() => {
    if (!performance) return [];
    return (['BULLISH', 'BEARISH', 'SIDEWAYS'] as const).map((label) => ({
      label, metrics: performance.per_class[label],
    })).filter((row) => row.metrics);
  }, [performance]);

  if (guest) return <section className="page-content predictions-page">
    <div className="page-heading">
      <div>
        <span className="eyebrow">DIRECTIONAL ANALYSIS <span className="eyebrow-line" /></span>
        <h1>Market predictions</h1>
        <p>Multi-timeframe directional views computed from completed Binance Spot candles, cross-checked against CoinGecko. These are analysis, not trading signals — there is no entry, stop, or target.</p>
      </div>
    </div>
    <div className="prediction-benchmarks">
      {(['15m', '1h', '4h', '24h'] as const).map((horizon) => <section className="panel prediction-card guest-preview-card" key={horizon}>
        <div className="prediction-card-head"><div><span className="eyebrow">HORIZON</span><h2>{horizon}</h2></div><span className="tag tone-warn">MEMBERS</span></div>
        <p className="page-note">{horizon === '15m' ? 'Short-term direction from completed 15m candles.' : `Directional view over the next ${horizon} with structural context.`} Protected prediction values appear after sign in.</p>
      </section>)}
    </div>
    <GuestLock title="Sign in or create an account to unlock market predictions."
      detail="Directional predictions, confidence, expected ranges, horizon history and performance analytics are available to signed-in members with an active trial or subscription. Public market overview and charts stay open." />
  </section>;

  return <section className="page-content predictions-page">
    <div className="page-heading">
      <div>
        <span className="eyebrow">DIRECTIONAL ANALYSIS <span className="eyebrow-line" /></span>
        <h1>Market predictions</h1>
        <p>Multi-timeframe directional views computed from completed Binance Spot candles, cross-checked against CoinGecko.
          These are analysis, not trading signals — there is no entry, stop, or target.</p>
      </div>
      <div className="heading-actions">
        <button className="button button-refresh" onClick={reload} disabled={state.status === 'loading'}>
          <span className={state.status === 'loading' ? 'refresh-icon is-spinning' : 'refresh-icon'} aria-hidden="true">↻</span>Refresh
        </button>
      </div>
    </div>

    {state.status === 'loading' && <LoadingState label="Loading market predictions" />}
    {state.status === 'error' && (() => {
      const copy = errorCopy(state.error);
      return <ErrorState title={copy.title} detail={copy.detail} onRetry={reload} />;
    })()}

    {data && data.items.length === 0 && <EmptyState
      title="No predictions stored yet"
      detail="The scheduler has not stored a prediction for any asset yet. Predictions update automatically after each completed 15-minute candle, and are independent of whether any trading signal qualifies." />}

    {data && data.items.length > 0 && <>
      {benchmarks.length > 0 && <div className="prediction-benchmarks">
        {benchmarks.map((prediction) => <PredictionCard
          key={prediction.symbol} prediction={prediction} featured now={now} />)}
      </div>}

      {others.length > 0 && <div className="panel prediction-table-panel">
        <div className="panel-heading">
          <div><span className="eyebrow">SUPPORTED ASSETS</span><h2>Other top assets</h2></div>
          <span className="count-chip">{others.length} assets</span>
        </div>
        <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr>
              <th scope="col">Asset</th><th scope="col">Price</th><th scope="col">24h</th>
              <th scope="col">15m</th><th scope="col">1H</th><th scope="col">4H</th>
              <th scope="col">Confidence</th><th scope="col">Updated</th>
            </tr></thead>
            <tbody>{others.map((prediction) => <tr key={prediction.symbol}>
              <th scope="row"><strong>{prediction.symbol}</strong><small>{prediction.asset_name ?? ''}</small></th>
              <td>{formatPrice(prediction.price)}</td>
              <td className={(prediction.change_24h_percent ?? 0) >= 0 ? 'chart-up' : 'chart-down'}>
                {prediction.change_24h_percent === null ? '—' : `${prediction.change_24h_percent > 0 ? '+' : ''}${prediction.change_24h_percent.toFixed(2)}%`}
              </td>
              <td><DirectionBadge direction={prediction.prediction_15m} /></td>
              <td><DirectionBadge direction={prediction.prediction_1h} /></td>
              <td><DirectionBadge direction={prediction.trend_4h} /></td>
              <td>{(prediction.confidence * 100).toFixed(0)}%</td>
              <td>{formatAge(prediction.generated_at, now)}</td>
            </tr>)}</tbody>
          </table>
        </div>
      </div>}

      {horizonData && horizonGroups.length > 0 && <div className="panel prediction-table-panel">
        <div className="panel-heading">
          <div><span className="eyebrow">MULTI-HORIZON OUTLOOK</span><h2>1H · 4H · 24H directional analysis</h2></div>
          <span className="count-chip">{horizonData.model_version}</span>
        </div>
        <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr>
              <th scope="col">Asset</th><th scope="col">1 hour</th><th scope="col">4 hours</th>
              <th scope="col">24 hours</th><th scope="col">Regime</th><th scope="col">Decision</th>
            </tr></thead>
            <tbody>{horizonGroups.map(([symbol, group]) => {
              const any = group['1h'] ?? group['4h'] ?? group['24h'];
              return <tr key={symbol}>
                <th scope="row"><strong>{symbol}</strong><small>{any?.price_at_prediction.toLocaleString(undefined, { maximumSignificantDigits: 8 })}</small></th>
                {(['1h', '4h', '24h'] as const).map((horizon) => {
                  const prediction = group[horizon];
                  return <td key={horizon}>{prediction ? <>
                    <HorizonBadge prediction={prediction} />
                    <small className="prediction-method">{horizonStateLabel(prediction, now)}</small>
                  </> : '—'}</td>;
                })}
                <td>{any?.regime.replaceAll('_', ' ') ?? '—'}</td>
                <td>{any ? formatTimestamp(any.decision_time) : '—'}</td>
              </tr>;
            })}</tbody>
          </table>
        </div>
        <p className="prediction-method">{horizonData.probability.note}</p>
        <p className="prediction-method">{horizonData.note}</p>
      </div>}

      {factorRows.length > 0 && <div className="panel prediction-table-panel">
        <div className="panel-heading">
          <div><span className="eyebrow">EVIDENCE</span><h2>Supporting and conflicting factors</h2></div>
          <span className="count-chip">BTC · ETH · SOL</span>
        </div>
        <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr>
              <th scope="col">Asset</th><th scope="col">Horizon</th><th scope="col">Call</th>
              <th scope="col">Expected move</th><th scope="col">Supporting</th><th scope="col">Conflicting</th>
            </tr></thead>
            <tbody>{factorRows.map((prediction) => <tr key={`${prediction.symbol}-${prediction.horizon}`}>
              <th scope="row"><strong>{prediction.symbol}</strong></th>
              <td>{prediction.horizon.toUpperCase()}</td>
              <td><HorizonBadge prediction={prediction} /></td>
              <td>{prediction.expected_move_percent === null || prediction.expected_move_percent === undefined
                ? '—' : `±${prediction.expected_move_percent.toFixed(2)}%`}</td>
              <td>{prediction.supporting_factors?.length ? prediction.supporting_factors.join('; ') : 'None strong enough'}</td>
              <td>{prediction.conflicting_factors?.length ? prediction.conflicting_factors.join('; ') : 'None'}</td>
            </tr>)}</tbody>
          </table>
        </div>
        <p className="prediction-method">Structural scores are bounded conviction, not probabilities. Expected move is
          ATR-scaled volatility context, not a forecast or target.</p>
      </div>}

      {performance && <div className="panel prediction-table-panel">
        <div className="panel-heading">
          <div><span className="eyebrow">RECORDED PERFORMANCE</span><h2>Matured prediction outcomes</h2></div>
          <span className="count-chip">{performance.evaluated} evaluated</span>
        </div>
        <dl className="prediction-levels">
          <div><dt>Directional accuracy</dt><dd>{performance.directional_accuracy === null ? 'No matured calls' : `${(performance.directional_accuracy * 100).toFixed(1)}%`}</dd></div>
          {performance.correct !== undefined && <div><dt>Correct / incorrect</dt><dd>{performance.correct} correct · {performance.incorrect ?? 0} incorrect</dd></div>}
          {performance.high_confidence && <div><dt>High-conviction accuracy</dt><dd>{performance.high_confidence.directional_accuracy === null
            ? 'No matured high-conviction calls'
            : `${(performance.high_confidence.directional_accuracy * 100).toFixed(1)}%`}
            <small className="prediction-method"> (n={performance.high_confidence.directional_predictions}, conviction ≥ {performance.high_confidence.threshold.toFixed(2)})</small></dd></div>}
          <div><dt>Coverage</dt><dd>{performance.coverage === null ? '—' : `${(performance.coverage * 100).toFixed(1)}%`}</dd></div>
          <div><dt>UNCERTAIN frequency</dt><dd>{performance.uncertain_frequency === null ? '—' : `${(performance.uncertain_frequency * 100).toFixed(1)}%`}</dd></div>
          <div><dt>Pending / total</dt><dd>{performance.pending} / {performance.total_predictions}</dd></div>
          <div><dt>Unresolved</dt><dd>{performance.pending} pending · {performance.unavailable} unavailable</dd></div>
        </dl>
        {symbolRows.length > 0 && <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr><th scope="col">Asset</th><th scope="col">Evaluated</th><th scope="col">Directional accuracy</th><th scope="col">UNCERTAIN</th></tr></thead>
            <tbody>{symbolRows.map(([symbol, metrics]) => <tr key={symbol}>
              <th scope="row"><strong>{symbol}</strong></th>
              <td>{metrics.evaluated}</td>
              <td>{metrics.directional_accuracy === null ? '—' : `${(metrics.directional_accuracy * 100).toFixed(1)}%`}
                <small className="prediction-method"> (n={metrics.directional_predictions})</small></td>
              <td>{metrics.uncertain_frequency === null ? '—' : `${(metrics.uncertain_frequency * 100).toFixed(1)}%`}</td>
            </tr>)}</tbody>
          </table>
        </div>}
        <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr><th scope="col">Horizon</th><th scope="col">Evaluated</th><th scope="col">Directional accuracy</th><th scope="col">UNCERTAIN</th></tr></thead>
            <tbody>{Object.entries(performance.by_horizon ?? {}).map(([horizon, metrics]) => <tr key={horizon}>
              <th scope="row"><strong>{horizon.toUpperCase()}</strong></th>
              <td>{metrics.evaluated}</td>
              <td>{metrics.directional_accuracy === null ? '—' : `${(metrics.directional_accuracy * 100).toFixed(1)}%`}</td>
              <td>{metrics.uncertain_frequency === null ? '—' : `${(metrics.uncertain_frequency * 100).toFixed(1)}%`}</td>
            </tr>)}</tbody>
          </table>
        </div>
        {performance.by_conviction && performance.by_conviction.length > 0 && <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr><th scope="col">Conviction</th><th scope="col">Matured</th><th scope="col">Directional</th><th scope="col">Correct / incorrect</th><th scope="col">Accuracy</th></tr></thead>
            <tbody>{performance.by_conviction.map((bucket) => <tr key={bucket.label}>
              <th scope="row"><strong>{bucket.label.replaceAll('_', ' ')}</strong><small className="prediction-method">{bucket.low.toFixed(2)}–{bucket.high.toFixed(2)}</small></th>
              <td>{bucket.evaluated}</td>
              <td>{bucket.directional_predictions}</td>
              <td>{bucket.correct} / {bucket.incorrect}</td>
              <td>{bucket.directional_accuracy === null ? '—' : `${(bucket.directional_accuracy * 100).toFixed(1)}%`}
                <small className="prediction-method"> (n={bucket.directional_predictions})</small></td>
            </tr>)}</tbody>
          </table>
        </div>}
        {classRows.length > 0 && <div className="prediction-table-wrap">
          <table className="prediction-table">
            <thead><tr><th scope="col">Class</th><th scope="col">Predicted</th><th scope="col">Realized</th><th scope="col">Precision</th><th scope="col">Recall</th></tr></thead>
            <tbody>{classRows.map(({ label, metrics }) => <tr key={label}>
              <th scope="row"><strong>{label}</strong></th>
              <td>{metrics.predicted}</td><td>{metrics.realized}</td>
              <td>{metrics.precision === null ? `Insufficient (n<${metrics.minimum_samples ?? 20})` : `${(metrics.precision * 100).toFixed(1)}%`}</td>
              <td>{metrics.recall === null ? `Insufficient (n<${metrics.minimum_samples ?? 20})` : `${(metrics.recall * 100).toFixed(1)}%`}</td>
            </tr>)}</tbody>
          </table>
        </div>}
        <p className="prediction-method">{performance.high_confidence?.note ?? 'Conviction buckets describe distance from a neutral score; they are not probabilities.'} UNCERTAIN is excluded from directional accuracy. {performance.calibration.available
          ? `Calibration is available on ${performance.calibration.samples ?? 0} probability estimates.`
          : 'No calibrated probability is published; structural scores are not probabilities.'}</p>
      </div>}

      {historyData && <div className="panel prediction-table-panel">
        <div className="panel-heading">
          <div><span className="eyebrow">PREDICTION LOG</span><h2>Historical predictions</h2></div>
          <span className="count-chip">{historyData.count} stored</span>
        </div>
        {historyData.items.length === 0
          ? <p className="prediction-method">No predictions stored yet. The automation flag enables background recording.</p>
          : <div className="prediction-table-wrap">
            <table className="prediction-table">
              <thead><tr>
                <th scope="col">Decision</th><th scope="col">Asset</th><th scope="col">Horizon</th>
                <th scope="col">Predicted</th><th scope="col">Status</th><th scope="col">Outcome</th><th scope="col">Result</th>
              </tr></thead>
              <tbody>{historyData.items.slice(0, 20).map((prediction) => <tr key={prediction.prediction_id ?? `${prediction.symbol}-${prediction.horizon}-${prediction.decision_time}`}>
                <th scope="row">{formatTimestamp(prediction.decision_time)}</th>
                <td>{prediction.symbol}</td>
                <td>{prediction.horizon.toUpperCase()}</td>
                <td><HorizonBadge prediction={prediction} /></td>
                <td>{prediction.status}</td>
                <td>{prediction.status === 'evaluated'
                  ? `${prediction.outcome_direction ?? '—'}${prediction.outcome_return_pct === null ? '' : ` · ${prediction.outcome_return_pct.toFixed(2)}%`}`
                  : prediction.status === 'unavailable' ? 'Outcome data unavailable' : 'Not matured'}</td>
                <td>{prediction.correct === null ? '—' : prediction.correct ? 'Correct' : 'Incorrect'}</td>
              </tr>)}</tbody>
            </table>
          </div>}
        <p className="prediction-method">Pending rows are left unresolved until their exact horizon candle closes; they never
          count toward accuracy.</p>
      </div>}

      <div className="panel prediction-footer-panel">
        <p><strong>Confidence is not a probability invented by a model.</strong> When the historical out-of-sample
          evidence is sufficient, it is the measured accuracy of this exact signal on the matching timeframe and
          score bucket ({data.calibration.available
            ? `calibrated ${data.calibration.generated_at ?? 'recently'} on ${data.calibration.symbols.join(', ')}`
            : 'calibration table not yet generated'}). Otherwise it is the raw bounded agreement score and the card
          says so explicitly.</p>
        <p className="prediction-note">{data.note} Last updated {formatTimestamp(data.last_updated)} · {formatAge(data.last_updated, now)}.</p>
      </div>
    </>}
  </section>;
}
