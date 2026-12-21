import type { PositionSizingView, RiskProfile, SignalRecord } from '../api/contracts';

// Mirrors backend/app/analysis/risk.py (illustrative retail taker model).
export const FEE_BPS_PER_SIDE = 10;
export const SLIPPAGE_BPS_PER_SIDE = 5;
export const SPREAD_BPS_ROUND_TRIP = 2;
export const ROUND_TRIP_COST_RATE = (2 * FEE_BPS_PER_SIDE + SPREAD_BPS_ROUND_TRIP + 2 * SLIPPAGE_BPS_PER_SIDE) / 10_000;
export const MAINTENANCE_MARGIN_RATE = 0.005;
export const MAX_SAFE_LEVERAGE_STOP_FRACTION = 0.5;
export const SUPPORTED_LEVERAGES = [5, 10, 20] as const;

export interface SizingInput {
  direction: 'LONG' | 'SHORT';
  entryLow: number;
  entryHigh: number;
  stopLoss: number;
  targets: Array<number | null | undefined>;
  accountEquity: number;
  leverage: number;
  riskPercent?: number | null;
  riskAmount?: number | null;
  costRate?: number;
  maintenanceMarginRate?: number;
}

export function entryReferencePrice(direction: 'LONG' | 'SHORT', entryLow: number, entryHigh: number) {
  return direction === 'LONG' ? entryHigh : entryLow;
}

export function calculatePositionSizing(input: SizingInput): PositionSizingView {
  const { direction, entryLow, entryHigh, stopLoss, accountEquity, leverage } = input;
  const costRate = input.costRate ?? ROUND_TRIP_COST_RATE;
  const maintenance = input.maintenanceMarginRate ?? MAINTENANCE_MARGIN_RATE;
  if (!Number.isFinite(accountEquity) || accountEquity <= 0) throw new Error('Account equity must be greater than zero.');
  if (!Number.isFinite(leverage) || leverage <= 1) throw new Error('Leverage must be greater than 1.');
  let riskBudget: number;
  let usedRiskPercent: number;
  if (input.riskAmount !== null && input.riskAmount !== undefined) {
    if (!Number.isFinite(input.riskAmount) || input.riskAmount <= 0) throw new Error('Risk amount must be greater than zero.');
    riskBudget = input.riskAmount;
    usedRiskPercent = riskBudget / accountEquity * 100;
  } else {
    const riskPercent = input.riskPercent ?? 1;
    if (!Number.isFinite(riskPercent) || riskPercent <= 0) throw new Error('Risk percentage must be greater than zero.');
    riskBudget = accountEquity * riskPercent / 100;
    usedRiskPercent = riskPercent;
  }
  const entryPrice = entryReferencePrice(direction, entryLow, entryHigh);
  const stopDistance = Math.abs(entryPrice - stopLoss);
  if (!Number.isFinite(stopDistance) || stopDistance <= 0) throw new Error('Stop distance must be greater than zero.');
  const costPerUnit = entryPrice * costRate;
  const lossPerUnit = stopDistance + costPerUnit;
  const positionSize = riskBudget / lossPerUnit;
  const notional = positionSize * entryPrice;
  const requiredMargin = notional / leverage;
  const freeMarginAfter = accountEquity - requiredMargin;
  const fees = notional * (FEE_BPS_PER_SIDE * 2 / 10_000);
  const slippage = notional * (SLIPPAGE_BPS_PER_SIDE * 2 / 10_000);
  const spread = notional * (SPREAD_BPS_ROUND_TRIP / 10_000);
  const totalCosts = notional * costRate;
  const stopDistancePercent = stopDistance / entryPrice;
  const profitAt = (target: number | null | undefined) => {
    if (target === null || target === undefined || !Number.isFinite(target)) return null;
    return positionSize * (Math.abs(target - entryPrice) - costPerUnit);
  };
  const liquidationMove = 1 / leverage - maintenance;
  const liquidationPrice = direction === 'LONG'
    ? entryPrice * (1 - liquidationMove)
    : entryPrice * (1 + liquidationMove);
  const safeBuffer = MAX_SAFE_LEVERAGE_STOP_FRACTION * Math.max(liquidationMove, 0);
  const stopInsideSafe = stopDistancePercent <= safeBuffer;

  const reasons: string[] = [];
  if (riskBudget > accountEquity) reasons.push(`Risk amount ${riskBudget.toFixed(2)} exceeds account equity ${accountEquity.toFixed(2)}.`);
  if (requiredMargin > accountEquity) reasons.push(`Required margin ${requiredMargin.toFixed(2)} exceeds available account equity ${accountEquity.toFixed(2)}.`);
  if (freeMarginAfter < 0) reasons.push('Free margin after opening this position would be negative.');
  let liquidationWarning: string | null = null;
  if (!stopInsideSafe) {
    liquidationWarning = `Stop is ${(stopDistancePercent * 100).toFixed(2)}% from entry, which is more than half of the estimated liquidation distance (${(Math.max(liquidationMove, 0) * 100).toFixed(2)}% price move at ${Math.round(leverage)}x). A lower leverage or a tighter structural stop reduces liquidation risk.`;
  }
  if (stopDistancePercent >= Math.max(liquidationMove, 0)) {
    reasons.push(`Stop distance ${(stopDistancePercent * 100).toFixed(2)}% is at or beyond the estimated liquidation distance ${(Math.max(liquidationMove, 0) * 100).toFixed(2)}% at ${Math.round(leverage)}x.`);
  }
  if (!Number.isFinite(positionSize) || positionSize <= 0 || !Number.isFinite(notional)) reasons.push('Calculated position size is invalid.');

  return {
    account_equity: accountEquity,
    risk_percent: usedRiskPercent,
    risk_amount: riskBudget,
    leverage,
    entry_price: entryPrice,
    stop_loss: stopLoss,
    stop_distance: stopDistance,
    stop_distance_percent: stopDistancePercent * 100,
    cost_per_unit: costPerUnit,
    position_size: positionSize,
    notional_exposure: notional,
    required_margin: requiredMargin,
    available_margin: accountEquity,
    free_margin_after: freeMarginAfter,
    gross_loss_at_stop: positionSize * stopDistance,
    estimated_loss_at_stop: positionSize * lossPerUnit,
    estimated_fees: fees,
    estimated_slippage: slippage,
    estimated_spread: spread,
    estimated_total_costs: totalCosts,
    estimated_gross_profit_tp1: positionSize * Math.abs((input.targets[0] ?? entryPrice) - entryPrice),
    estimated_gross_profit_tp2: positionSize * Math.abs((input.targets[1] ?? entryPrice) - entryPrice),
    estimated_gross_profit_tp3: input.targets[2] === null || input.targets[2] === undefined
      ? null : positionSize * Math.abs(input.targets[2]! - entryPrice),
    estimated_profit_tp1: profitAt(input.targets[0]) ?? 0,
    estimated_profit_tp2: profitAt(input.targets[1]) ?? 0,
    estimated_profit_tp3: profitAt(input.targets[2]),
    liquidation_price: liquidationPrice,
    liquidation_move_percent: Math.max(liquidationMove, 0) * 100,
    stop_inside_safe_liquidation_buffer: stopInsideSafe,
    liquidation_warning: liquidationWarning,
    suitable: reasons.length === 0,
    suitability_reason: reasons.length ? reasons.join(' | ') : null,
  };
}

export function sizingFromProfile(profile: RiskProfile | null | undefined, leverage: number): PositionSizingView | null {
  if (!profile) return null;
  const key = `${Math.round(leverage)}x`;
  return profile.position_sizing?.[key] ?? null;
}

export function defaultSizingInputs(signal: SignalRecord) {
  const defaults = signal.risk_profile?.account_defaults;
  const leverageOptions = defaults?.leverage_options ?? [...SUPPORTED_LEVERAGES];
  const suitable = signal.risk_profile?.suitable_leverages ?? [];
  const preferred = suitable.find((key) => key === '10x') ?? suitable[0] ?? `${leverageOptions[0] ?? 10}x`;
  const leverage = Number.parseInt(preferred, 10) || 10;
  const accountEquity = defaults?.account_equity ?? 10_000;
  return { accountEquity, riskPercent: defaults?.risk_percent ?? 1, leverage, leverageOptions };
}
