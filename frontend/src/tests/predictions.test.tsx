import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { HorizonHistory, HorizonOverview, HorizonPrediction, MarketPrediction, PredictionOverview, PredictionPerformance } from '../api/contracts';
import { PredictionsPage } from '../pages/PredictionsPage';

const MockApiError = vi.hoisted(() => class extends Error {
  kind = 'http';
  constructor(message: string) { super(message); this.name = 'ApiError'; }
});
vi.mock('../api/client', () => ({
  ApiError: MockApiError,
  api: {
    predictions: vi.fn(), predictionHistory: vi.fn(),
    horizonPredictions: vi.fn(), predictionPerformance: vi.fn(),
    predictionHorizonHistory: vi.fn(),
  },
}));
const apiMock = vi.mocked(api);

function prediction(overrides: Partial<MarketPrediction> = {}): MarketPrediction {
  return {
    prediction_id: 'p1',
    symbol: 'BTC/USDT',
    market_type: 'crypto',
    asset_name: 'Bitcoin',
    rank: 1,
    direction: 'UP',
    confidence: 0.41,
    confidence_method: 'calibrated on 22636 chronological out-of-sample predictions generated 2026-12-06',
    raw_confidence: 0.74,
    prediction_15m: 'UP',
    prediction_1h: 'UP',
    trend_4h: 'UP',
    momentum_strength: 62.4,
    reversal_risk: 0.3,
    expected_range: { low: 61000, high: 62500, basis: '15m ATR14 x1.0 around last close' },
    support: 60200,
    resistance: 63400,
    bullish_scenario: 'Continuation while 15m holds EMA20.',
    bearish_scenario: 'Reversal below EMA20 targets support.',
    generated_at: '2026-12-07T10:00:00Z',
    expires_at: '2026-12-07T10:15:00Z',
    candle_close: '2026-12-07T10:00:00Z',
    data_sources: { '15m': 'binance_spot', '1h': 'binance_spot', '4h': 'binance_spot' },
    data_as_of: { '15m': '2026-12-07T10:00:00Z', '1h': '2026-12-07T10:00:00Z', '4h': '2026-12-07T08:00:00Z' },
    price: 61750,
    change_24h_percent: 1.8,
    cross_check: { provider: 'coingecko', price: 61780, discrepancy_percent: 0.0486, consistent: true },
    reasons: ['4h trend: UP; 1h trend: UP; 15m trend: UP; 15m momentum: UP.'],
    ...overrides,
  };
}

function overview(items: MarketPrediction[]): PredictionOverview {
  return {
    items,
    count: items.length,
    benchmarks: ['BTC/USDT', 'ETH/USDT'],
    last_updated: items[0]?.generated_at ?? null,
    calibration: { generated_at: '2026-12-06', symbols: ['BTC/USDT', 'ETH/USDT'], available: true },
    note: 'Directional market analysis over completed Binance Spot candles.',
  };
}

function horizonPrediction(overrides: Partial<HorizonPrediction> = {}): HorizonPrediction {
  return {
    prediction_id: 'h1', symbol: 'BTC/USDT', market_type: 'crypto', horizon: '1h',
    decision_time: '2026-12-07T10:00:00Z', generated_at: '2026-12-07T10:01:00Z',
    matures_at: '2026-12-07T11:00:00Z', direction: 'BULLISH', structural_score: 0.68,
    score_method: 'structural agreement', calibrated_probability: null, win_probability: null,
    probability_method: 'not calibrated', regime: 'strong_bull',
    expected_move_percent: 1.42, expected_range_note: 'ATR-scaled, not a forecast',
    supporting_factors: ['EMA trend alignment (component +0.55)'], conflicting_factors: [],
    features: {}, model_version: 'horizon-structural-v1', strategy_version: 'frozen',
    price_at_prediction: 61750, data_as_of: {}, reasons: [], status: 'evaluated',
    evaluated_at: '2026-12-07T11:00:00Z', outcome_direction: 'BULLISH',
    outcome_return_pct: 1.2, outcome_price: 62500, correct: true,
    ...overrides,
  };
}

const emptyHorizon: HorizonOverview = {
  items: [], count: 0, symbols: [], benchmarks: ['BTC/USDT', 'ETH/USDT', 'SOL/USDT'],
  horizons: ['1h', '4h', '24h'], model_version: 'horizon-structural-v1',
  strategy_version: 'frozen', probability: { available: false, note: 'not calibrated' },
  note: 'Predictions are analysis, not trading signals.',
};

const emptyPerformance: PredictionPerformance = {
  overall: {
    total_predictions: 0, pending: 0, unavailable: 0, evaluated: 0, coverage: null,
    directional_predictions: 0, uncertain_predictions: 0, uncertain_frequency: null,
    directional_accuracy: null, accuracy_including_uncertain: null,
    confusion_matrix: {}, per_class: {}, minimum_class_samples: 20,
    calibration: { available: false }, note: 'not probabilities',
  },
  checked_at: '2026-12-07T10:00:00Z', filters: { symbol: null, horizon: null },
  model_version: 'horizon-structural-v1', strategy_version: 'frozen', note: 'not probabilities',
};

const emptyHistory: HorizonHistory = {
  items: [], count: 0, limit: 30,
  filters: { symbol: null, horizon: null, direction: null, status: null },
  checked_at: '2026-12-07T10:00:00Z',
};

beforeEach(() => {
  apiMock.horizonPredictions.mockResolvedValue(emptyHorizon);
  apiMock.predictionPerformance.mockResolvedValue(emptyPerformance);
  apiMock.predictionHorizonHistory.mockResolvedValue(emptyHistory);
});

afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('market predictions page', () => {
  it('shows BTC and ETH prominently with every required prediction field', async () => {
    apiMock.predictions.mockResolvedValue(overview([
      prediction(),
      prediction({ symbol: 'ETH/USDT', asset_name: 'Ethereum', rank: 2, price: 3100,
        change_24h_percent: -0.9, direction: 'SIDEWAYS', prediction_15m: 'SIDEWAYS',
        confidence: 0.38, reversal_risk: 0.55, cross_check: null }),
    ]));
    render(<PredictionsPage />);

    expect(await screen.findByRole('heading', { name: 'BTC/USDT' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'ETH/USDT' })).toBeInTheDocument();
    expect(screen.getAllByText('Bitcoin').length).toBeGreaterThan(0);
    expect(screen.getByText('61,750')).toBeInTheDocument();
    expect(screen.getByText('+1.80% 24h')).toBeInTheDocument();
    expect(screen.getByText('-0.90% 24h')).toBeInTheDocument();
    expect(screen.getAllByText('15 MIN').length).toBeGreaterThan(0);
    expect(screen.getAllByText('1 HOUR').length).toBeGreaterThan(0);
    expect(screen.getAllByText('4 HOUR').length).toBeGreaterThan(0);
    expect(screen.getAllByText('62').length).toBeGreaterThan(0);
    expect(screen.getByText('30%')).toBeInTheDocument();
    expect(screen.getAllByText('60,200').length).toBeGreaterThan(0);
    expect(screen.getAllByText('63,400').length).toBeGreaterThan(0);
    expect(screen.getAllByText('61,000 – 62,500').length).toBeGreaterThan(0);
    expect(screen.getByText(/coingecko cross-check/i)).toBeInTheDocument();
    expect(screen.getAllByText(/calibrated on 22636/).length).toBeGreaterThan(0);
    // A prediction carries no trade plan.
    expect(screen.queryByText(/stop loss/i)).toBeNull();
    expect(screen.queryByText(/entry price/i)).toBeNull();
  });

  it('lists non-benchmark assets in a table and marks unsupported ranges honestly', async () => {
    apiMock.predictions.mockResolvedValue(overview([
      prediction(),
      prediction({ symbol: 'ETH/USDT', asset_name: 'Ethereum', rank: 2, price: 3100,
        expected_range: null, confidence_method: 'bounded multi-timeframe agreement score; not yet calibrated' }),
      prediction({ symbol: 'SOL/USDT', asset_name: 'Solana', rank: 6, price: 140 }),
    ]));
    render(<PredictionsPage />);
    expect(await screen.findByText('Other top assets')).toBeInTheDocument();
    expect(screen.getByRole('rowheader', { name: /SOL\/USDT/ })).toBeInTheDocument();
    expect(screen.getByText('Not statistically supported')).toBeInTheDocument();
    expect(screen.getByText(/not yet calibrated/)).toBeInTheDocument();
  });

  it('explains an empty feed without looking broken', async () => {
    apiMock.predictions.mockResolvedValue(overview([]));
    render(<PredictionsPage />);
    expect(await screen.findByText('No predictions stored yet')).toBeInTheDocument();
    expect(screen.getByText(/independent of whether any trading signal qualifies/)).toBeInTheDocument();
  });

  it('shows factors, per-asset accuracy, unresolved counts and historical outcomes', async () => {
    apiMock.predictions.mockResolvedValue(overview([prediction()]));
    apiMock.horizonPredictions.mockResolvedValue({
      ...emptyHorizon,
      items: [
        horizonPrediction(),
        horizonPrediction({ prediction_id: 'h2', symbol: 'ETH/USDT', horizon: '4h',
          direction: 'UNCERTAIN', status: 'pending', correct: null, outcome_direction: null,
          outcome_return_pct: null, evaluated_at: null,
          supporting_factors: [], conflicting_factors: ['MACD momentum (component -0.31)'],
          expected_move_percent: null }),
      ],
      count: 2, symbols: ['BTC/USDT', 'ETH/USDT'],
    });
    apiMock.predictionPerformance.mockResolvedValue({
      ...emptyPerformance,
      overall: {
        ...emptyPerformance.overall, total_predictions: 4, pending: 1, unavailable: 1,
        evaluated: 3, directional_predictions: 3, directional_accuracy: 0.6667,
        uncertain_frequency: 0.25,
        by_symbol: {
          'BTC/USDT': { ...emptyPerformance.overall, evaluated: 2, directional_predictions: 2, directional_accuracy: 0.5 },
          'SOL/USDT': { ...emptyPerformance.overall, evaluated: 1, directional_predictions: 1, directional_accuracy: 1 },
        },
      },
    });
    apiMock.predictionHorizonHistory.mockResolvedValue({
      ...emptyHistory, count: 2,
      items: [
        horizonPrediction(),
        horizonPrediction({ prediction_id: 'h3', symbol: 'SOL/USDT', direction: 'BEARISH',
          outcome_direction: 'BULLISH', correct: false, outcome_return_pct: 2.1 }),
      ],
    });
    render(<PredictionsPage />);

    expect(await screen.findByText('Supporting and conflicting factors')).toBeInTheDocument();
    expect(screen.getByText(/EMA trend alignment/)).toBeInTheDocument();
    expect(screen.getByText(/MACD momentum \(component -0.31\)/)).toBeInTheDocument();
    expect(screen.getByText('Unresolved')).toBeInTheDocument();
    expect(screen.getByText('1 pending · 1 unavailable')).toBeInTheDocument();
    expect(screen.getByText('Historical predictions')).toBeInTheDocument();
    expect(screen.getAllByText('Incorrect').length).toBeGreaterThan(0);
    expect(screen.getByText('SOL/USDT', { selector: 'th strong' })).toBeInTheDocument();
  });

  it('reports an API failure with a retry action', async () => {
    apiMock.predictions.mockRejectedValue(new Error('Prediction service offline'));
    render(<PredictionsPage />);
    expect(await screen.findByText('Prediction service offline')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /try again/i })).toBeInTheDocument();
  });
});
