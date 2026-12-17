import { useCallback, useEffect, useMemo, useState } from 'react';
import { api } from '../api/client';
import type {
  HorizonDirection, HorizonKey, HorizonOverview, HorizonPrediction,
  MarketPrediction, PredictionDirection, PredictionOverview,
} from '../api/contracts';
import { ErrorState, LoadingState } from './States';

const SYMBOLS = ['BTC/USDT', 'ETH/USDT'] as const;
type Horizon = '15m' | HorizonKey;
const HORIZONS: Horizon[] = ['15m', '1h', '4h', '24h'];

// Predictions change after a completed candle. A longer poll avoids extra reads.
const REFRESH_MS = 300_000;
// A row older than this is shown as stale rather than as current analysis.
const STALE_AFTER_MS: Record<Horizon, number> = {
  '15m': 45 * 60_000,
  '1h': 3 * 3_600_000,
  '4h': 6 * 3_600_000,
  '24h': 26 * 3_600_000,
};

interface SummaryRow {
  symbol: string;
  horizon: Horizon;
  direction: string;
  tone: string;
  expectedMove: string;
  status: string;
  statusTone: string;
  timestamp: string | null;
  age: string;
  stale: boolean;
  confidence: string | null;
}

function formatTimestamp(iso: string | null | undefined) {
  if (!iso) return '—';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '—';
  return `${new Intl.DateTimeFormat(undefined, {
    dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC',
  }).format(date)} UTC`;
}

function formatAge(iso: string | null, now: number) {
  if (!iso) return 'timestamp unavailable';
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return 'timestamp unavailable';
  const seconds = Math.max(0, Math.round((now - at) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86_400) return `${(seconds / 3600).toFixed(1)}h ago`;
  return `${(seconds / 86_400).toFixed(1)}d ago`;
}

function formatPrice(value: number) {
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 7 }).format(value);
}

function shortDirection(direction: PredictionDirection): { label: string; tone: string } {
  if (direction === 'UP') return { label: 'Bullish', tone: 'tag tone-good' };
  if (direction === 'DOWN') return { label: 'Bearish', tone: 'tag tone-short' };
  return { label: 'Neutral', tone: 'tag tone-muted' };
}

function horizonDirection(direction: HorizonDirection): { label: string; tone: string } {
  if (direction === 'BULLISH') return { label: 'Bullish', tone: 'tag tone-good' };
  if (direction === 'BEARISH') return { label: 'Bearish', tone: 'tag tone-short' };
  if (direction === 'SIDEWAYS') return { label: 'Neutral', tone: 'tag tone-muted' };
  // UNCERTAIN is a real prediction class, not a missing one. Keep it distinct.
  return { label: 'Uncertain', tone: 'tag tone-warn' };
}

function horizonStatus(status: HorizonPrediction['status']): { label: string; tone: string } {
  if (status === 'evaluated') return { label: 'Evaluated', tone: 'tag tone-good' };
  if (status === 'pending') return { label: 'Pending', tone: 'tag tone-warn' };
  return { label: 'Unavailable', tone: 'tag tone-muted' };
}

function isStale(iso: string | null, horizon: Horizon, now: number) {
  if (!iso) return true;
  const at = Date.parse(iso);
  if (!Number.isFinite(at)) return true;
  return now - at > STALE_AFTER_MS[horizon];
}

function missingRow(symbol: string, horizon: Horizon): SummaryRow {
  return {
    symbol, horizon, direction: 'Unavailable', tone: 'tag tone-muted',
    expectedMove: '—', status: 'Unavailable', statusTone: 'tag tone-muted',
    timestamp: null, age: 'no stored prediction', stale: false, confidence: null,
  };
}

function buildRows(
  overview: PredictionOverview | null,
  horizons: HorizonOverview | null,
  now: number,
): SummaryRow[] {
  const rows: SummaryRow[] = [];
  for (const symbol of SYMBOLS) {
    const item: MarketPrediction | undefined = overview?.items.find((entry) => entry.symbol === symbol);
    if (!item) {
      rows.push(missingRow(symbol, '15m'));
    } else {
      const direction = shortDirection(item.prediction_15m);
      const stale = isStale(item.generated_at, '15m', now);
      const calibrated = Boolean(overview?.calibration.available)
        && item.confidence_method.toLowerCase().startsWith('calibrated');
      const range = item.expected_range;
      rows.push({
        symbol, horizon: '15m', direction: direction.label, tone: direction.tone,
        expectedMove: range ? `${formatPrice(range.low)} – ${formatPrice(range.high)}` : '—',
        status: 'Available',
        statusTone: 'tag tone-good',
        timestamp: item.generated_at, age: formatAge(item.generated_at, now),
        stale,
        confidence: calibrated ? `${(item.confidence * 100).toFixed(0)}%` : null,
      });
    }
    for (const horizon of HORIZONS.slice(1) as HorizonKey[]) {
      const record = horizons?.items.find((entry) => entry.symbol === symbol && entry.horizon === horizon);
      if (!record) {
        rows.push(missingRow(symbol, horizon));
        continue;
      }
      const direction = horizonDirection(record.direction);
      const status = horizonStatus(record.status);
      const stale = isStale(record.generated_at, horizon, now);
      const move = record.expected_move_percent;
      const calibrated = record.calibrated_probability !== null
        && Boolean(horizons?.probability.available);
      rows.push({
        symbol, horizon, direction: direction.label, tone: direction.tone,
        expectedMove: move === null || move === undefined
          ? '—' : `${move > 0 ? '+' : ''}${move.toFixed(2)}%`,
        status: status.label,
        statusTone: status.tone,
        timestamp: record.generated_at, age: formatAge(record.generated_at, now),
        stale,
        confidence: calibrated && record.calibrated_probability !== null
          ? `${(record.calibrated_probability * 100).toFixed(0)}%` : null,
      });
    }
  }
  return rows;
}

interface SummaryState {
  overview: PredictionOverview | null;
  horizons: HorizonOverview | null;
  overviewError: string | null;
  horizonsError: string | null;
  loading: boolean;
}

export function LivePredictionSummary() {
  const [state, setState] = useState<SummaryState>({
    overview: null, horizons: null, overviewError: null, horizonsError: null, loading: true,
  });
  const [reload, setReload] = useState(0);
  const [now, setNow] = useState(() => Date.now());

  const retry = useCallback(() => setReload((value) => value + 1), []);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setState((current) => ({ ...current, loading: true }));
    Promise.allSettled([
      api.predictions({ signal: controller.signal }),
      api.horizonPredictions({ signal: controller.signal }),
    ]).then(([overviewResult, horizonResult]) => {
      if (!active) return;
      setState({
        overview: overviewResult.status === 'fulfilled' ? overviewResult.value : null,
        horizons: horizonResult.status === 'fulfilled' ? horizonResult.value : null,
        overviewError: overviewResult.status === 'rejected'
          ? (overviewResult.reason instanceof Error ? overviewResult.reason.message : 'Prediction data is unavailable.')
          : null,
        horizonsError: horizonResult.status === 'rejected'
          ? (horizonResult.reason instanceof Error ? horizonResult.reason.message : 'Horizon predictions are unavailable.')
          : null,
        loading: false,
      });
    });
    return () => { active = false; controller.abort(); };
  }, [reload]);

  useEffect(() => {
    const tick = window.setInterval(() => setNow(Date.now()), 60_000);
    const refresh = window.setInterval(() => setReload((value) => value + 1), REFRESH_MS);
    return () => { window.clearInterval(tick); window.clearInterval(refresh); };
  }, []);

  const rows = useMemo(
    () => buildRows(state.overview, state.horizons, now),
    [state.overview, state.horizons, now],
  );

  const bothFailed = !state.loading && state.overview === null && state.horizons === null
    && (state.overviewError || state.horizonsError);
  const partialFailure = (state.overviewError || state.horizonsError) && !bothFailed;
  const staleCount = rows.filter((row) => row.stale).length;

  return <section className="panel" aria-label="Live prediction summary">
    <div className="panel-heading">
      <div>
        <span className="eyebrow">MARKET PREDICTIONS · SEPARATE FROM TRADING SIGNALS</span>
        <h2>Live prediction summary</h2>
      </div>
      <span className="count-chip">BTC · ETH</span>
    </div>

    {state.loading && !state.overview && !state.horizons
      ? <LoadingState label="Loading market predictions" />
      : bothFailed
        ? <ErrorState title="Predictions unavailable"
            detail={state.overviewError ?? state.horizonsError ?? 'Prediction data is unavailable.'}
            onRetry={retry} />
        : <>
          {partialFailure && <p className="panel-footnote" role="status">
            Some prediction data is unavailable: {state.overviewError ?? state.horizonsError}. Missing rows are shown as Unavailable, not as Neutral.
          </p>}
          <div className="table-scroll">
            <table className="admin-table" aria-label="BTC and ETH predictions">
              <thead><tr>
                <th scope="col">Asset</th><th scope="col">Horizon</th><th scope="col">Direction</th>
                <th scope="col">Expected move</th><th scope="col">Status</th>
                <th scope="col">Prediction time</th><th scope="col">Confidence</th>
              </tr></thead>
              <tbody>{rows.map((row) => <tr key={`${row.symbol}:${row.horizon}`}>
                <th scope="row">{row.symbol}</th>
                <td>{row.horizon.toUpperCase()}</td>
                <td><span className={row.tone}>{row.direction}</span></td>
                <td>{row.expectedMove}</td>
                <td>
                  <span className={row.statusTone}>{row.status}</span>
                </td>
                <td>
                  {formatTimestamp(row.timestamp)}
                  <small>{row.age}</small>
                  {row.stale && <small> · <span className="tag tone-warn">Stale</span> stale data, not current analysis</small>}
                </td>
                <td>{row.confidence ?? '—'}</td>
              </tr>)}</tbody>
            </table>
          </div>
          {staleCount > 0 && <p className="panel-footnote" role="status">
            {staleCount} prediction row{staleCount === 1 ? ' is' : 's are'} stale. Stale rows keep their last stored value and are not current analysis.
          </p>}
          <p className="panel-footnote">
            Predictions are directional analysis with a time horizon. They are not trading signals and carry no entry, stop-loss or take-profit. Confidence is shown only when the stored value is calibrated; otherwise a dash is shown. Expected move is shown only when the backend supplies it.
          </p>
        </>}
  </section>;
}
