import { useEffect, useMemo, useRef } from 'react';
import {
  CandlestickSeries, ColorType, CrosshairMode, HistogramSeries, LineSeries, createChart, createSeriesMarkers,
  type IChartApi, type ISeriesApi, type ISeriesMarkersPluginApi, type SeriesMarker, type Time, type UTCTimestamp,
} from 'lightweight-charts';
import type { CandleIndicators, ChartSignalMarker, MarketCandle } from '../api/contracts';
import { useResolvedTheme } from '../theme/ThemeContext';

/** Overlay catalogue shared by the chart and its legend. */
export const EMA_OVERLAYS = [
  { key: 'ema20', label: 'EMA 20', color: 'var(--ema20)', fallback: '#65a8ff' },
  { key: 'ema50', label: 'EMA 50', color: 'var(--ema50)', fallback: '#eab968' },
  { key: 'ema200', label: 'EMA 200', color: 'var(--ema200)', fallback: '#aa91ff' },
] as const;

export type EmaKey = (typeof EMA_OVERLAYS)[number]['key'];

const CHART_COLORS = {
  up: '#4cd6a2',
  down: '#f08083',
  line: '#202a36',
  grid: 'rgba(32, 42, 54, .55)',
  text: '#8794a4',
};

/** Resolves a `var(--token)` colour to a concrete value for the chart canvas. */
function resolveColor(value: string, fallback: string): string {
  const match = /^var\((--[\w-]+)\)$/.exec(value.trim());
  if (!match || typeof getComputedStyle !== 'function') return fallback;
  return getComputedStyle(document.documentElement).getPropertyValue(match[1]!).trim() || fallback;
}

/** Applies an alpha channel to a hex colour so volume bars stay theme-aware. */
function withAlpha(hex: string, alpha: number): string {
  const match = /^#([0-9a-f]{6})$/i.exec(hex.trim());
  if (!match) return hex;
  const value = parseInt(match[1]!, 16);
  return `rgba(${(value >> 16) & 255}, ${(value >> 8) & 255}, ${value & 255}, ${alpha})`;
}

/** Chart colours follow the active theme through the shared CSS variables. */
function readChartColors() {
  if (typeof window === 'undefined' || typeof getComputedStyle !== 'function') return CHART_COLORS;
  const style = getComputedStyle(document.documentElement);
  const read = (name: string, fallback: string) => style.getPropertyValue(name).trim() || fallback;
  return {
    up: read('--chart-up', CHART_COLORS.up),
    down: read('--chart-down', CHART_COLORS.down),
    line: read('--line', CHART_COLORS.line),
    grid: read('--line-soft', CHART_COLORS.grid),
    text: read('--muted', CHART_COLORS.text),
  };
}

export function emaAvailability(indicators: CandleIndicators | null): Record<EmaKey, boolean> {
  const available = (values: (number | null)[] | undefined) =>
    Array.isArray(values) && values.some((value) => value !== null && Number.isFinite(value));
  return {
    ema20: available(indicators?.ema20),
    ema50: available(indicators?.ema50),
    ema200: available(indicators?.ema200),
  };
}

export function hasVolume(candles: MarketCandle[]): boolean {
  return candles.some((candle) => candle.volume !== null && Number.isFinite(candle.volume));
}

function emaPoints(candles: MarketCandle[], values: (number | null)[] | undefined) {
  if (!values) return [];
  return candles.flatMap((candle, index) => {
    const value = values[index];
    return value === null || value === undefined || !Number.isFinite(value)
      ? []
      : [{ time: candle.time as UTCTimestamp, value }];
  });
}

/**
 * Turns the API's validated signal markers into chart markers. Only LONG/SHORT
 * signals whose timestamp coincides with a returned candle are drawn, because a
 * marker at an arbitrary time would not sit on any bar. No marker is synthesized.
 */
export function signalMarkers(candles: MarketCandle[], signals: ChartSignalMarker[] | undefined, colors: { up: string; down: string } = CHART_COLORS): SeriesMarker<Time>[] {
  if (!signals || signals.length === 0) return [];
  const candleTimes = new Set(candles.map((candle) => candle.time));
  return signals
    .filter((signal) => (signal.direction === 'LONG' || signal.direction === 'SHORT') && candleTimes.has(signal.time))
    .map((signal) => signal.direction === 'LONG'
      ? {
        time: signal.time as UTCTimestamp,
        position: 'belowBar' as const,
        shape: 'arrowUp' as const,
        color: colors.up,
        text: `LONG ${signal.status.replaceAll('_', ' ')}`,
      }
      : {
        time: signal.time as UTCTimestamp,
        position: 'aboveBar' as const,
        shape: 'arrowDown' as const,
        color: colors.down,
        text: `SHORT ${signal.status.replaceAll('_', ' ')}`,
      });
}

/**
 * Reusable candlestick chart. It only draws values supplied by the API: a gap in
 * an indicator series stays a gap, and no overlay is invented when the batch is
 * too short to compute it.
 */
export function MarketChart({ candles, indicators, signals, symbol, timeframe }: {
  candles: MarketCandle[];
  indicators: CandleIndicators | null;
  signals?: ChartSignalMarker[];
  symbol: string;
  timeframe: string;
}) {
  const theme = useResolvedTheme();
  const colors = useMemo(() => readChartColors(), [theme]);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null);
  const emaSeriesRef = useRef<Partial<Record<EmaKey, ISeriesApi<'Line'>>>>({});
  const markersRef = useRef<ISeriesMarkersPluginApi<Time> | null>(null);

  const availability = useMemo(() => emaAvailability(indicators), [indicators]);
  const volumeAvailable = useMemo(() => hasVolume(candles), [candles]);

  // Create the chart and its series once; data updates are applied separately.
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const chart = createChart(container, {
      autoSize: false,
      width: container.clientWidth || 640,
      height: container.clientHeight || 360,
      layout: {
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor: colors.text,
        fontFamily: 'Inter, ui-sans-serif, system-ui, sans-serif',
        fontSize: 10,
      },
      grid: { vertLines: { color: colors.grid }, horzLines: { color: colors.grid } },
      rightPriceScale: { borderColor: colors.line, scaleMargins: { top: 0.08, bottom: 0.28 } },
      timeScale: { borderColor: colors.line, timeVisible: true, secondsVisible: false, rightOffset: 4 },
      localization: { locale: 'en-US' },
      crosshair: { mode: CrosshairMode.Normal },
      handleScroll: { vertTouchDrag: false },
    });
    chartRef.current = chart;

    candleSeriesRef.current = chart.addSeries(CandlestickSeries, {
      upColor: colors.up, downColor: colors.down,
      borderUpColor: colors.up, borderDownColor: colors.down,
      wickUpColor: colors.up, wickDownColor: colors.down,
      priceLineVisible: false,
    });
    volumeSeriesRef.current = chart.addSeries(HistogramSeries, {
      priceFormat: { type: 'volume' },
      priceScaleId: '',
      lastValueVisible: false,
      priceLineVisible: false,
    });
    chart.priceScale('').applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    emaSeriesRef.current = Object.fromEntries(EMA_OVERLAYS.map(({ key, color, fallback }) => [key,
      chart.addSeries(LineSeries, {
        color: resolveColor(color, fallback), lineWidth: 1, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false,
      })])) as Partial<Record<EmaKey, ISeriesApi<'Line'>>>;
    markersRef.current = createSeriesMarkers(candleSeriesRef.current);

    const resize = () => {
      const element = containerRef.current;
      if (!element) return;
      const width = element.clientWidth;
      const height = element.clientHeight;
      if (width > 0 && height > 0) chart.applyOptions({ width, height });
      chart.timeScale().applyOptions({});
    };
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(resize);
    if (observer) observer.observe(container);
    else window.addEventListener('resize', resize);

    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', resize);
      markersRef.current?.detach();
      chart.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      volumeSeriesRef.current = null;
      emaSeriesRef.current = {};
      markersRef.current = null;
    };
  }, [colors]);

  // Apply the newest batch. Runs after the creation effect on mount.
  useEffect(() => {
    candleSeriesRef.current?.setData(candles.map((candle) => ({
      time: candle.time as UTCTimestamp,
      open: candle.open, high: candle.high, low: candle.low, close: candle.close,
    })));
    volumeSeriesRef.current?.setData(candles.flatMap((candle) => candle.volume === null
      ? []
      : [{
        time: candle.time as UTCTimestamp,
        value: candle.volume,
        color: candle.close >= candle.open ? withAlpha(colors.up, .45) : withAlpha(colors.down, .45),
      }]));
    for (const overlay of EMA_OVERLAYS) {
      emaSeriesRef.current[overlay.key]?.setData(emaPoints(candles, indicators?.[overlay.key]));
    }
    markersRef.current?.setMarkers(signalMarkers(candles, signals, colors));
    chartRef.current?.timeScale().fitContent();
  }, [candles, indicators, signals, colors]);

  const emaLabels = EMA_OVERLAYS.map((overlay) => availability[overlay.key]
    ? overlay.label
    : `${overlay.label} n/a`);
  const drawnSignals = useMemo(() => signalMarkers(candles, signals, colors), [candles, signals, colors]);

  return <div className="market-chart-shell">
    <div className="chart-legend" aria-label="Chart legend">
      <span className="chart-legend-item"><i className="chart-legend-candle" aria-hidden="true" />Candles</span>
      {volumeAvailable && <span className="chart-legend-item"><i className="chart-legend-volume" aria-hidden="true" />Volume</span>}
      {EMA_OVERLAYS.map((overlay) => <span key={overlay.key}
        className={`chart-legend-item${availability[overlay.key] ? '' : ' is-unavailable'}`}>
        <i className="chart-legend-line" style={{ background: availability[overlay.key] ? overlay.color : undefined }} aria-hidden="true" />
        {availability[overlay.key] ? overlay.label : `${overlay.label} n/a`}
      </span>)}
      {drawnSignals.length > 0 && <span className="chart-legend-item">
        <i className="chart-legend-line" style={{ background: colors.up }} aria-hidden="true" />
        Signal markers ({drawnSignals.length})
      </span>}
    </div>
    <div className="chart-canvas" ref={containerRef} role="img" data-testid="market-chart"
      aria-label={`${symbol} ${timeframe} candlestick chart with ${candles.length} completed candles and overlays: ${emaLabels.join(', ')}`} />
    {!volumeAvailable && <p className="chart-note">Volume is not provided for this market, so no volume histogram is drawn.</p>}
    {EMA_OVERLAYS.some((overlay) => !availability[overlay.key]) && <p className="chart-note">
      Overlays marked n/a need more completed candles or are unavailable for this batch; they are not estimated.
    </p>}
  </div>;
}
