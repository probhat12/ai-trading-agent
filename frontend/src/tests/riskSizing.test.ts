import { describe, expect, it } from 'vitest';
import { calculatePositionSizing, ROUND_TRIP_COST_RATE } from '../pages/riskSizing';

const longInput = {
  direction: 'LONG' as const,
  entryLow: 99.9,
  entryHigh: 100.1,
  stopLoss: 97.6,
  targets: [106.65, 108.65, 111.15],
  accountEquity: 10_000,
  riskPercent: 1,
};

describe('position sizing and leverage calculator', () => {
  it('keeps account risk equal across 5x, 10x and 20x and changes only margin', () => {
    const views = [5, 10, 20].map((leverage) => calculatePositionSizing({ ...longInput, leverage }));
    expect(views[0].position_size).toBeCloseTo(views[1].position_size, 10);
    expect(views[0].notional_exposure).toBeCloseTo(views[2].notional_exposure, 10);
    for (const [index, view] of views.entries()) {
      expect(view.estimated_loss_at_stop).toBeCloseTo(100, 6);
      expect(view.required_margin).toBeCloseTo(view.notional_exposure / [5, 10, 20][index], 8);
      expect(view.estimated_fees).toBeCloseTo(view.notional_exposure * 0.002, 8);
      expect(view.estimated_slippage).toBeCloseTo(view.notional_exposure * 0.001, 8);
      expect(view.estimated_total_costs).toBeCloseTo(view.notional_exposure * ROUND_TRIP_COST_RATE, 8);
      expect(view.suitable).toBe(true);
    }
    expect(views[0].required_margin).toBeCloseTo(views[1].required_margin * 2, 8);
  });

  it('does not increase position size when the stop is wider', () => {
    const narrow = calculatePositionSizing({ ...longInput, leverage: 10 });
    const wide = calculatePositionSizing({ ...longInput, stopLoss: 95.65, leverage: 10 });
    expect(wide.estimated_loss_at_stop).toBeCloseTo(100, 6);
    expect(wide.position_size).toBeLessThan(narrow.position_size);
    expect(wide.notional_exposure).toBeLessThan(narrow.notional_exposure);
  });

  it('computes net target returns after costs and supports risk amount input', () => {
    const view = calculatePositionSizing({ ...longInput, leverage: 10, riskPercent: null, riskAmount: 200 });
    expect(view.risk_amount).toBeCloseTo(200, 8);
    expect(view.estimated_loss_at_stop).toBeCloseTo(200, 6);
    expect(view.estimated_profit_tp2).toBeGreaterThan(view.estimated_profit_tp1);
    expect(view.estimated_profit_tp1).toBeCloseTo(view.estimated_gross_profit_tp1 - view.estimated_total_costs, 8);
    expect(view.estimated_profit_tp2).toBeCloseTo(view.estimated_gross_profit_tp2 - view.estimated_total_costs, 8);
  });

  it('shows a liquidation warning at high leverage and rejects unavailable margin', () => {
    const risky = calculatePositionSizing({ ...longInput, leverage: 20 });
    expect(risky.stop_inside_safe_liquidation_buffer).toBe(false);
    expect(risky.liquidation_warning).toContain('liquidation distance');
    expect(risky.liquidation_price).toBeCloseTo(100.1 * (1 - (1 / 20 - 0.005)), 8);

    const tooLarge = calculatePositionSizing({ ...longInput, leverage: 5, accountEquity: 10, riskPercent: 100 });
    expect(tooLarge.suitable).toBe(false);
    expect(tooLarge.suitability_reason).toContain('Required margin');
  });

  it('mirrors liquidation price for SHORT setups', () => {
    const short = calculatePositionSizing({
      direction: 'SHORT', entryLow: 99.9, entryHigh: 100.1, stopLoss: 102.4,
      targets: [93.35, 91.35, 88.85], accountEquity: 10_000, riskPercent: 1, leverage: 10,
    });
    expect(short.entry_price).toBe(99.9);
    expect(short.liquidation_price).toBeCloseTo(99.9 * (1 + (1 / 10 - 0.005)), 8);
    expect(short.estimated_loss_at_stop).toBeCloseTo(100, 6);
  });
});
