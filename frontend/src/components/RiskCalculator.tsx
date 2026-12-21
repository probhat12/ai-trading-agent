import { useMemo, useState } from 'react';
import type { SignalRecord } from '../api/contracts';
import { calculatePositionSizing, defaultSizingInputs, ROUND_TRIP_COST_RATE, SUPPORTED_LEVERAGES } from '../pages/riskSizing';

function money(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 2 }).format(value);
}
function price(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 9 }).format(value);
}
function quantity(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  return new Intl.NumberFormat(undefined, { maximumSignificantDigits: 8 }).format(value);
}

export function RiskCalculator({ signal }: { signal: SignalRecord }) {
  const defaults = useMemo(() => defaultSizingInputs(signal), [signal]);
  const [leverage, setLeverage] = useState<number>(defaults.leverage);
  const [accountEquity, setAccountEquity] = useState<number>(defaults.accountEquity);
  const [riskMode, setRiskMode] = useState<'percent' | 'amount'>('percent');
  const [riskValue, setRiskValue] = useState<number>(defaults.riskPercent);

  if (signal.direction === 'WAIT' || signal.entry_low === null || signal.entry_high === null
      || signal.stop_loss === null || signal.target1 === null || signal.target2 === null) {
    return null;
  }
  const direction = signal.direction;
  let view = null;
  let error: string | null = null;
  try {
    view = calculatePositionSizing({
      direction,
      entryLow: signal.entry_low,
      entryHigh: signal.entry_high,
      stopLoss: signal.stop_loss,
      targets: [signal.target1, signal.target2, signal.target3 ?? null],
      accountEquity,
      leverage,
      riskPercent: riskMode === 'percent' ? riskValue : null,
      riskAmount: riskMode === 'amount' ? riskValue : null,
    });
  } catch (reason) {
    error = reason instanceof Error ? reason.message : 'Sizing inputs are invalid.';
  }

  return <section className="panel detail-span risk-calculator">
    <div className="panel-heading"><div><span className="eyebrow">POSITION SIZING &amp; LEVERAGE</span>
      <h2>Account risk calculator</h2>
      <p className="section-note">Change your account equity, risk per trade and leverage. Position size comes from the stop distance and costs; leverage only changes required margin and liquidation distance. Figures are estimates, not a profitability claim.</p></div></div>
    <div className="risk-inputs">
      <label>Account equity (USD)<input aria-label="Account equity" type="number" min="1" step="100" value={accountEquity} onChange={(event) => setAccountEquity(Number(event.target.value))} /></label>
      <label>Risk mode<select aria-label="Risk mode" value={riskMode} onChange={(event) => {
        const mode = event.target.value as 'percent' | 'amount';
        setRiskMode(mode);
        setRiskValue(mode === 'percent' ? defaults.riskPercent : accountEquity * defaults.riskPercent / 100);
      }}><option value="percent">Risk percentage (%)</option><option value="amount">Risk amount (USD)</option></select></label>
      <label>{riskMode === 'percent' ? 'Risk per trade (%)' : 'Risk per trade (USD)'}<input aria-label={riskMode === 'percent' ? 'Risk percentage' : 'Risk amount'} type="number" min="0.01" step={riskMode === 'percent' ? '0.1' : '10'} value={riskValue} onChange={(event) => setRiskValue(Number(event.target.value))} /></label>
      <div className="risk-leverage" role="group" aria-label="Leverage selection">
        <small>LEVERAGE</small>
        <div className="risk-leverage-buttons">
          {SUPPORTED_LEVERAGES.map((option) => <button key={option} type="button" className={`button ${leverage === option ? 'is-active' : ''}`} aria-pressed={leverage === option} onClick={() => setLeverage(option)}>{option}x</button>)}
        </div>
      </div>
    </div>
    {error ? <p className="risk-warning" role="alert">{error}</p> : view && <>
      {view.liquidation_warning && <p className="risk-warning" role="alert">{view.liquidation_warning}</p>}
      {!view.suitable && view.suitability_reason && !view.liquidation_warning && <p className="risk-warning" role="alert">{view.suitability_reason}</p>}
      <div className="risk-result-grid" aria-label="Position sizing results">
        <div><small>POSITION SIZE</small><strong>{quantity(view.position_size)}</strong><span>{signal.symbol.split('/')[0]}</span></div>
        <div><small>NOTIONAL EXPOSURE</small><strong>{money(view.notional_exposure)}</strong><span>entry ref {price(view.entry_price)}</span></div>
        <div><small>REQUIRED MARGIN @ {leverage}x</small><strong>{money(view.required_margin)}</strong><span>free margin {money(view.free_margin_after)}</span></div>
        <div><small>ACCOUNT LOSS AT STOP</small><strong>{money(view.estimated_loss_at_stop)}</strong><span>{view.stop_distance_percent.toFixed(2)}% stop distance</span></div>
        <div><small>PROFIT AT TP1 (NET)</small><strong>{money(view.estimated_profit_tp1)}</strong><span>gross {money(view.estimated_gross_profit_tp1)}</span></div>
        <div><small>PROFIT AT TP2 (NET)</small><strong>{money(view.estimated_profit_tp2)}</strong><span>gross {money(view.estimated_gross_profit_tp2)}</span></div>
        <div><small>PROFIT AT TP3 (NET)</small><strong>{money(view.estimated_profit_tp3)}</strong><span>gross {money(view.estimated_gross_profit_tp3)}</span></div>
        <div><small>ESTIMATED COSTS</small><strong>{money(view.estimated_total_costs)}</strong><span>fees {money(view.estimated_fees)} · slippage {money(view.estimated_slippage)} · spread {money(view.estimated_spread)}</span></div>
        <div><small>LIQUIDATION PRICE (EST.)</small><strong>{price(view.liquidation_price)}</strong><span>{view.liquidation_move_percent.toFixed(2)}% price move</span></div>
        <div><small>RISK BUDGET</small><strong>{money(view.risk_amount)}</strong><span>{view.risk_percent.toFixed(2)}% of {money(view.account_equity)}</span></div>
      </div>
      <p className="chart-note">Round-trip cost model: {((ROUND_TRIP_COST_RATE) * 100).toFixed(2)}% of notional ({String(signal.risk_profile?.cost_model?.fee_bps_per_side ?? 10)} bps fee per side, {String(signal.risk_profile?.cost_model?.slippage_bps_per_side ?? 5)} bps slippage per side, {String(signal.risk_profile?.cost_model?.spread_bps_round_trip ?? 2)} bps spread round trip). Funding is not included. The suggested stop-loss is always shown above and is never hidden.</p>
    </>}
  </section>;
}
