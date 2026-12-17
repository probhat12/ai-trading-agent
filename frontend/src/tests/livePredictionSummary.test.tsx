import { cleanup, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type {
  HorizonOverview, HorizonPrediction, MarketPrediction, PredictionOverview,
} from '../api/contracts';
import { LivePredictionSummary } from '../components/LivePredictionSummary';

vi.mock('../api/client', () => ({ api: { predictions: vi.fn(), horizonPredictions: vi.fn() } }));
const apiMock = vi.mocked(api);

const fresh = () => new Date(Date.now() - 60_000).toISOString();
const stale = () => new Date(Date.now() - 5 * 3_600_000).toISOString();

function prediction(overrides: Partial<MarketPrediction> = {}): MarketPrediction {
  return {
    prediction_id: 'p1', symbol: 'BTC/USDT', market_type: 'crypto', asset_name: 'Bitcoin',
    rank: 1, direction: 'UP', confidence: 0.41,
    confidence_method: 'calibrated on 22636 chronological out-of-sample 15m predictions',
    raw_confidence: 0.7, prediction_15m: 'UP', prediction_1h: 'UP', trend_4h: 'UP',
    momentum_strength: 60, reversal_risk: 0.3,
    expected_range: { low: 61000, high: 62500, basis: '15m ATR14 x1.0 around last close' },
    support: 60200, resistance: 63400,
    bullish_scenario: 'Continuation while 15m holds EMA20.',
    bearish_scenario: 'Reversal below EMA20 targets support.',
    generated_at: fresh(), expires_at: fresh(), candle_close: fresh(),
    data_sources: { '15m': 'binance_spot' }, data_as_of: { '15m': fresh() },
    price: 61750, change_24h_percent: 1.8, cross_check: null, reasons: [],
    ...overrides,
  };
}

function overview(items: MarketPrediction[], calibrated = true): PredictionOverview {
  return {
    items, count: items.length, benchmarks: ['BTC/USDT', 'ETH/USDT'],
    last_updated: items[0]?.generated_at ?? null,
    calibration: { generated_at: calibrated ? '2026-12-06' : null, symbols: calibrated ? ['BTC/USDT'] : [], available: calibrated },
    note: 'A prediction is not a trading signal.',
  };
}

function horizonPrediction(overrides: Partial<HorizonPrediction> = {}): HorizonPrediction {
  return {
    prediction_id: 'h1', symbol: 'BTC/USDT', market_type: 'crypto', horizon: '1h',
    decision_time: fresh(), generated_at: fresh(), matures_at: fresh(),
    direction: 'BULLISH', structural_score: 0.68, score_method: 'structural agreement',
    calibrated_probability: null, win_probability: null, probability_method: 'not calibrated',
    regime: 'strong_bull', expected_move_percent: 1.42, expected_range_note: 'ATR-scaled',
    supporting_factors: [], conflicting_factors: [], features: {},
    model_version: 'horizon-structural-v1', strategy_version: 'frozen',
    price_at_prediction: 61750, data_as_of: {}, reasons: [], status: 'pending',
    evaluated_at: null, outcome_direction: null, outcome_return_pct: null,
    outcome_price: null, correct: null,
    ...overrides,
  };
}

function horizons(items: HorizonPrediction[], probabilityAvailable = false): HorizonOverview {
  return {
    items, count: items.length, symbols: ['BTC/USDT', 'ETH/USDT'],
    benchmarks: ['BTC/USDT', 'ETH/USDT'], horizons: ['1h', '4h', '24h'],
    model_version: 'horizon-structural-v1', strategy_version: 'frozen',
    probability: { available: probabilityAvailable, note: 'Structural score is not a probability.' },
    note: 'Multi-horizon directional analysis.',
  };
}

const emptyOverview = () => overview([], false);
const emptyHorizons = () => horizons([]);

function rowFor(symbol: string, horizon: string) {
  const table = screen.getByRole('table', { name: 'BTC and ETH predictions' });
  const rows = within(table).getAllByRole('row');
  const match = rows.find((row) => within(row).queryByText(symbol)
    && within(row).queryByText(horizon));
  if (!match) throw new Error(`No row for ${symbol} ${horizon}`);
  return match;
}

beforeEach(() => {
  apiMock.predictions.mockResolvedValue(emptyOverview());
  apiMock.horizonPredictions.mockResolvedValue(emptyHorizons());
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('live prediction summary', () => {
  it('shows BTC and ETH across 15m, 1h, 4h and 24h without mixing signal terms', async () => {
    apiMock.predictions.mockResolvedValue(overview([
      prediction(),
      prediction({ symbol: 'ETH/USDT', asset_name: 'Ethereum', prediction_15m: 'DOWN',
        confidence: 0.3, confidence_method: 'bounded multi-timeframe agreement score; not yet calibrated',
        expected_range: null }),
    ]));
    apiMock.horizonPredictions.mockResolvedValue(horizons([
      horizonPrediction({ horizon: '1h', expected_move_percent: 1.42, status: 'pending' }),
      horizonPrediction({ horizon: '4h', direction: 'BEARISH', expected_move_percent: -0.5, status: 'evaluated' }),
      horizonPrediction({ horizon: '24h', direction: 'UNCERTAIN', expected_move_percent: null, status: 'pending' }),
      horizonPrediction({ symbol: 'ETH/USDT', horizon: '1h', direction: 'SIDEWAYS', expected_move_percent: 0, status: 'pending' }),
      horizonPrediction({ symbol: 'ETH/USDT', horizon: '4h', direction: 'BULLISH', expected_move_percent: 2.1, status: 'evaluated' }),
      horizonPrediction({ symbol: 'ETH/USDT', horizon: '24h', direction: 'BEARISH', expected_move_percent: -3, status: 'unavailable' }),
    ]));
    render(<LivePredictionSummary />);

    expect(await screen.findByRole('heading', { name: 'Live prediction summary' })).toBeInTheDocument();
    for (const horizon of ['15M', '1H', '4H', '24H']) {
      const table = await screen.findByRole('table', { name: 'BTC and ETH predictions' });
      expect(within(table).getAllByText(horizon)).toHaveLength(2);
    }
    const btc15 = rowFor('BTC/USDT', '15M');
    expect(within(btc15).getByText('Bullish')).toBeInTheDocument();
    expect(btc15).toHaveTextContent('61,000 – 62,500');
    // Calibrated overall confidence is shown only for BTC.
    expect(within(btc15).getByText('41%')).toBeInTheDocument();
    const eth15 = rowFor('ETH/USDT', '15M');
    expect(within(eth15).getByText('Bearish')).toBeInTheDocument();
    // Uncalibrated confidence and missing range are not shown as numbers.
    expect(eth15).not.toHaveTextContent('30%');
    expect(within(eth15).queryByText('41%')).not.toBeInTheDocument();

    expect(rowFor('BTC/USDT', '4H')).toHaveTextContent('-0.50%');
    expect(rowFor('BTC/USDT', '4H')).toHaveTextContent('Evaluated');
    expect(rowFor('BTC/USDT', '24H')).toHaveTextContent('Uncertain');
    expect(rowFor('ETH/USDT', '1H')).toHaveTextContent('Neutral');
    expect(rowFor('ETH/USDT', '24H')).toHaveTextContent('Unavailable');
    expect(rowFor('ETH/USDT', '4H')).toHaveTextContent('+2.10%');
    // Prediction wording stays separate from trading signal wording.
    expect(screen.getByText(/They are not trading signals and carry no entry, stop-loss or take-profit/)).toBeInTheDocument();
    expect(screen.queryByText('LONG')).not.toBeInTheDocument();
    expect(screen.queryByText('SHORT')).not.toBeInTheDocument();
  });

  it('shows missing predictions as Unavailable and never as Neutral', async () => {
    apiMock.predictions.mockResolvedValue(overview([prediction()]));
    apiMock.horizonPredictions.mockResolvedValue(emptyHorizons());
    render(<LivePredictionSummary />);

    expect(await screen.findByRole('table', { name: 'BTC and ETH predictions' })).toBeInTheDocument();
    const row = rowFor('ETH/USDT', '15M');
    expect(within(row).getAllByText('Unavailable')).toHaveLength(2);
    expect(within(row).queryByText('Neutral')).not.toBeInTheDocument();
    expect(row).toHaveTextContent('no stored prediction');
    for (const horizon of ['1H', '4H', '24H']) {
      const missing = rowFor('ETH/USDT', horizon);
      expect(within(missing).getAllByText('Unavailable')).toHaveLength(2);
      expect(within(missing).queryByText('Neutral')).not.toBeInTheDocument();
    }
  });

  it('shows stale data clearly instead of presenting it as current', async () => {
    apiMock.predictions.mockResolvedValue(overview([
      prediction({ generated_at: stale(), expires_at: stale(), candle_close: stale() }),
    ]));
    apiMock.horizonPredictions.mockResolvedValue(horizons([
      horizonPrediction({ horizon: '1h', generated_at: stale(), status: 'evaluated' }),
    ]));
    render(<LivePredictionSummary />);

    expect(await screen.findByRole('table', { name: 'BTC and ETH predictions' })).toBeInTheDocument();
    const stale15 = rowFor('BTC/USDT', '15M');
    expect(within(stale15).getByText('Stale')).toBeInTheDocument();
    expect(stale15).toHaveTextContent('stale data, not current analysis');
    const stale1h = rowFor('BTC/USDT', '1H');
    expect(within(stale1h).getByText('Stale')).toBeInTheDocument();
    // The stored outcome status is still visible beside the stale marker.
    expect(within(stale1h).getByText('Evaluated')).toBeInTheDocument();
    expect(screen.getByText(/2 prediction rows are stale/)).toBeInTheDocument();
  });

  it('shows calibrated horizon confidence only when calibration is available', async () => {
    apiMock.horizonPredictions.mockResolvedValue(horizons([
      horizonPrediction({ horizon: '1h', calibrated_probability: 0.62 }),
    ], true));
    render(<LivePredictionSummary />);
    expect(await screen.findByRole('table', { name: 'BTC and ETH predictions' })).toBeInTheDocument();
    expect(rowFor('BTC/USDT', '1H')).toHaveTextContent('62%');

    cleanup();
    apiMock.horizonPredictions.mockResolvedValue(horizons([
      horizonPrediction({ horizon: '1h', calibrated_probability: 0.62 }),
    ], false));
    render(<LivePredictionSummary />);
    expect(await screen.findByRole('table', { name: 'BTC and ETH predictions' })).toBeInTheDocument();
    expect(rowFor('BTC/USDT', '1H')).not.toHaveTextContent('62%');
  });

  it('keeps 15m data when only horizon data fails and marks missing rows unavailable', async () => {
    apiMock.predictions.mockResolvedValue(overview([prediction()]));
    apiMock.horizonPredictions.mockRejectedValue(new Error('HTTP 503'));
    render(<LivePredictionSummary />);

    expect(await screen.findByText(/Some prediction data is unavailable: HTTP 503/)).toBeInTheDocument();
    expect(rowFor('BTC/USDT', '15M')).toHaveTextContent('Bullish');
    expect(rowFor('BTC/USDT', '1H')).toHaveTextContent('Unavailable');
  });

  it('shows an unavailable state when both prediction feeds fail', async () => {
    apiMock.predictions.mockRejectedValue(new Error('HTTP 503'));
    apiMock.horizonPredictions.mockRejectedValue(new Error('HTTP 503'));
    render(<LivePredictionSummary />);
    expect(await screen.findByText('Predictions unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });
});
