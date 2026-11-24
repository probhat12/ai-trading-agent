export const MIN_WIN_RATE_SAMPLE = 5;

export type AnalyticsSignal = {
  direction?: string | null;
  status?: string | null;
  symbol?: string | null;
  market_type?: string | null;
  status_updated_at?: string | null;
};

export interface OutcomeBucket {
  symbol: string;
  marketType: string;
  targetReached: number;
  stoppedOut: number;
  otherClosed: number;
  active: number;
  unclassified: number;
  total: number;
}

export interface AnalyticsSummary {
  total: number;
  active: number;
  closed: number;
  targetReached: number;
  stoppedOut: number;
  invalidated: number;
  expired: number;
  missingStatus: number;
  evaluatedOutcomes: number;
  targetShare: number | null;
  targetShareUnavailableReason: string | null;
  directionCounts: Record<'LONG' | 'SHORT' | 'WAIT' | 'unknown', number>;
  breakdown: OutcomeBucket[];
  monthlyOutcomes: Array<{ month: string; targetReached: number; stoppedOut: number }>;
}

function monthKey(timestamp: string | null | undefined) {
  if (!timestamp) return null;
  const date = new Date(timestamp);
  return Number.isFinite(date.getTime()) ? date.toISOString().slice(0, 7) : null;
}

export function summarizeSignals(records: AnalyticsSignal[]): AnalyticsSummary {
  const directionCounts = { LONG: 0, SHORT: 0, WAIT: 0, unknown: 0 };
  const byMarketSymbol = new Map<string, OutcomeBucket>();
  const byMonth = new Map<string, { month: string; targetReached: number; stoppedOut: number }>();
  let active = 0;
  let targetReached = 0;
  let stoppedOut = 0;
  let invalidated = 0;
  let expired = 0;
  let missingStatus = 0;

  for (const record of records) {
    if (record.direction === 'LONG' || record.direction === 'SHORT' || record.direction === 'WAIT') directionCounts[record.direction] += 1;
    else directionCounts.unknown += 1;

    const symbol = record.symbol?.trim() || 'Unknown symbol';
    const marketType = record.market_type?.trim() || 'Unknown market';
    const key = `${marketType}\u0000${symbol}`;
    let bucket = byMarketSymbol.get(key);
    if (!bucket) {
      bucket = { symbol, marketType, targetReached: 0, stoppedOut: 0, otherClosed: 0, active: 0, unclassified: 0, total: 0 };
      byMarketSymbol.set(key, bucket);
    }
    bucket.total += 1;

    switch (record.status) {
      case 'active': active += 1; bucket.active += 1; break;
      case 'target_reached':
        targetReached += 1; bucket.targetReached += 1;
        { const month = monthKey(record.status_updated_at); if (month) { const item = byMonth.get(month) ?? { month, targetReached: 0, stoppedOut: 0 }; item.targetReached += 1; byMonth.set(month, item); } }
        break;
      case 'stopped_out':
        stoppedOut += 1; bucket.stoppedOut += 1;
        { const month = monthKey(record.status_updated_at); if (month) { const item = byMonth.get(month) ?? { month, targetReached: 0, stoppedOut: 0 }; item.stoppedOut += 1; byMonth.set(month, item); } }
        break;
      case 'invalidated': invalidated += 1; bucket.otherClosed += 1; break;
      case 'expired': expired += 1; bucket.otherClosed += 1; break;
      default: missingStatus += 1; bucket.unclassified += 1; break;
    }
  }

  const evaluatedOutcomes = targetReached + stoppedOut;
  const enoughOutcomes = evaluatedOutcomes >= MIN_WIN_RATE_SAMPLE;
  return {
    total: records.length,
    active,
    closed: targetReached + stoppedOut + invalidated + expired,
    targetReached,
    stoppedOut,
    invalidated,
    expired,
    missingStatus,
    evaluatedOutcomes,
    targetShare: enoughOutcomes ? targetReached / evaluatedOutcomes : null,
    targetShareUnavailableReason: enoughOutcomes ? null : `At least ${MIN_WIN_RATE_SAMPLE} recorded target or stop outcomes are needed; ${evaluatedOutcomes} available.`,
    directionCounts,
    breakdown: [...byMarketSymbol.values()].sort((a, b) => b.total - a.total || a.marketType.localeCompare(b.marketType) || a.symbol.localeCompare(b.symbol)),
    monthlyOutcomes: [...byMonth.values()].sort((a, b) => a.month.localeCompare(b.month)),
  };
}
