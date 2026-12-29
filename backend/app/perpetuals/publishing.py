"""Convert a qualified perpetual opportunity assessment into a signal record.

Only actionable LONG/SHORT assessments that already passed the perpetual
opportunity gates (structural stop, TP1/TP2/TP3, net reward/risk after costs,
leverage/margin/liquidation checks) can become signals. WAIT assessments are
never published.
"""
from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any

from app.signals.models import SignalCreate

from .models import Contract, OpportunityAssessment

STRATEGY_NAME = "perpetuals_structural_v1"


def _target_value(assessment: OpportunityAssessment, index: int, field: str, default: float | None = None) -> float | None:
    if len(assessment.targets) <= index:
        return default
    value = assessment.targets[index].get(field)
    return float(value) if isinstance(value, (int, float)) else default


def signal_create_from_assessment(
    assessment: OpportunityAssessment,
    contract: Contract,
    *,
    account_equity: float = 10_000.0,
    risk_percent: float = 1.0,
) -> SignalCreate:
    """Build a validated SignalCreate from a qualified assessment.

    Raises ``ValueError`` when the assessment is not actionable or lacks a
    complete ordered plan. Perpetual contracts are recorded as crypto market
    instruments with the exchange-prefixed contract identity.
    """
    if assessment.direction not in ("LONG", "SHORT"):
        raise ValueError("only LONG/SHORT perpetual assessments can be published")
    plan_values = (assessment.entry_low, assessment.entry_high, assessment.stop_loss,
                   _target_value(assessment, 0, "price"), _target_value(assessment, 1, "price"))
    if any(value is None for value in plan_values):
        raise ValueError("perpetual assessment has an incomplete trade plan")
    if len(assessment.targets) < 2:
        raise ValueError("perpetual assessment requires at least two targets")
    generated_at = assessment.generated_at.astimezone(timezone.utc)
    target3 = _target_value(assessment, 2, "price")
    costs = assessment.costs or {}
    reward_risk = assessment.reward_risk or {}
    leverage = assessment.leverage or {}
    liquidation = assessment.liquidation or {}
    stop_payload = liquidation.get("stop_distance_percent")
    stop_distance_percent = float(stop_payload) if isinstance(stop_payload, (int, float)) else 0.0
    round_trip_cost = float(costs.get("total_round_trip_cost_rate") or 0.0)
    recommended_leverage = leverage.get("recommended")
    reasoning = [assessment.reason]
    if assessment.explanation is not None:
        reasoning.extend(assessment.explanation.measured_evidence)
    if assessment.missing_data_warnings:
        reasoning.append("Data limitations: " + ", ".join(assessment.missing_data_warnings))
    targets_view: list[dict[str, Any]] = []
    for index, row in enumerate(assessment.targets[:3]):
        targets_view.append({
            "label": row.get("label", f"TP{index + 1}"),
            "price": row.get("price"),
            "reward_risk": row.get("gross_reward_risk"),
            "net_reward_risk": row.get("net_reward_risk"),
            "source": row.get("source", "structure"),
        })
    risk_profile: dict[str, Any] = {
        "version": "perpetuals_structural_v1",
        "disclaimer": assessment.disclaimer,
        "cost_model": {
            "fee_bps_per_side": costs.get("fee_bps_per_side"),
            "slippage_bps_per_side": costs.get("slippage_bps_per_side"),
            "spread_bps_round_trip": costs.get("spread_bps"),
            "funding_rate_per_interval": costs.get("funding_rate_per_interval"),
            "funding_cost_rate": costs.get("funding_cost_rate"),
            "total_round_trip_cost_rate": round_trip_cost,
            "round_trip_cost_percent": round_trip_cost * 100.0,
        },
        "account_defaults": {
            "account_equity": account_equity,
            "risk_percent": risk_percent,
            "risk_amount": account_equity * risk_percent / 100.0,
            "leverage_options": [int(recommended_leverage)] if isinstance(recommended_leverage, (int, float)) else [],
        },
        "stop": {
            "price": assessment.stop_loss,
            "distance_percent": stop_distance_percent,
            "atr_multiple": None,
            "source": "liquidity_structure_plus_buffer",
            "explanation": assessment.structural_invalidation or assessment.reason,
            "never_hidden": True,
        },
        "targets": targets_view,
        "net_reward_risk": reward_risk.get("tp1_net"),
        "net_target2_reward_risk": reward_risk.get("tp2_net"),
        "net_target3_reward_risk": reward_risk.get("tp3_net"),
        "round_trip_cost_percent": round_trip_cost * 100.0,
        "position_sizing": {
            "recommended": {
                "leverage": recommended_leverage,
                "position_size": leverage.get("position_size"),
                "notional_exposure": leverage.get("notional_exposure"),
                "required_margin": assessment.margin_requirement,
            },
        },
        "suitable_leverages": [f"{int(recommended_leverage)}x"] if isinstance(recommended_leverage, (int, float)) else [],
        "market_context": {
            "regime": "perpetual_structure",
            "notes": [
                "Perpetual structural setup with costs, funding estimate and liquidation analysis.",
                "Not a guaranteed return. Funding and slippage can differ from estimates.",
            ],
        },
        "portfolio_limits": {},
        "warnings": list(assessment.missing_data_warnings),
        "direction": assessment.direction,
        "entry_reference_price": assessment.entry_high if assessment.direction == "LONG" else assessment.entry_low,
        "reward_risk": reward_risk,
        "leverage": leverage,
        "margin_requirement": assessment.margin_requirement,
        "loss_at_stop": assessment.loss_at_stop,
        "liquidation": liquidation,
        "confidence": assessment.confidence,
    }
    return SignalCreate.model_validate({
        "instrument_id": contract.contract_id,
        "symbol": f"{contract.underlying}/{contract.quote_currency}",
        "market_type": "crypto",
        "direction": assessment.direction,
        "strategy_name": STRATEGY_NAME,
        "generated_at": generated_at,
        "expires_at": generated_at + timedelta(days=7),
        "data_sources": {"1h": f"{contract.exchange.value}_perp", "15m": f"{contract.exchange.value}_perp"},
        "data_as_of": {"1h": generated_at, "15m": generated_at},
        "data_age_seconds": {"1h": 0.0, "15m": 0.0},
        "indicators": {
            "confidence": assessment.confidence,
            "exchange": contract.exchange.value,
            "native_symbol": contract.native_symbol,
        },
        "reasons": tuple(reasoning),
        "invalidation_conditions": (
            assessment.structural_invalidation or assessment.reason,
        ),
        "timeframe": "1h",
        "entry_low": assessment.entry_low,
        "entry_high": assessment.entry_high,
        "stop_loss": assessment.stop_loss,
        "target1": _target_value(assessment, 0, "price"),
        "target2": _target_value(assessment, 1, "price"),
        "risk_per_unit": reward_risk.get("risk_per_unit"),
        "reward_risk": reward_risk.get("tp1_gross"),
        "target2_reward_risk": reward_risk.get("tp2_gross"),
        "target3": target3,
        "target3_reward_risk": reward_risk.get("tp3_gross") if target3 is not None else None,
        "stop_explanation": assessment.structural_invalidation or assessment.reason,
        "market_regime": "perpetual_structure",
        "risk_profile": risk_profile,
    })


__all__ = ["STRATEGY_NAME", "signal_create_from_assessment"]
