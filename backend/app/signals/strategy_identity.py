"""Resolve the exact frozen strategy version/commit for observed signals."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Explicit mapping from the strategy name stored by the live analyzers to the
# registered version key. The strategy code itself is not modified.
STRATEGY_VERSIONS: dict[str, str] = {
    "contextual_market_analysis_v1": "contextual.market_analysis@1.0.0",
    "contextual_market_analysis_v2": "contextual.market_analysis@2.0.0",
    "contextual_market_analysis_v3": "contextual.market_analysis@3.0.0",
    "multi_timeframe_trend_confirmation_v1": "stage3.baseline@1.0.0",
    "stage3.baseline@1.0.0": "stage3.baseline@1.0.0",
    "experiment.a.trend_quality@1.0.0": "experiment.a.trend_quality@1.0.0",
}


def strategy_version_for(strategy_name: str | None) -> str | None:
    """Return the exact registered strategy version for a stored name."""
    if not strategy_name:
        return None
    normalized = str(strategy_name).strip()
    if normalized in STRATEGY_VERSIONS:
        return STRATEGY_VERSIONS[normalized]
    # Already in id@version form.
    if "@" in normalized:
        return normalized
    return normalized


def _git_head() -> str | None:
    """Read the repository HEAD when running directly from a checkout."""
    try:
        root = Path(__file__).resolve().parents[3]
        git_dir = root / ".git"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref: "):
            ref = git_dir / head.split(" ", 1)[1]
            if ref.is_file():
                return ref.read_text(encoding="utf-8").strip() or None
            packed = git_dir / "packed-refs"
            if packed.is_file():
                ref_name = head.split(" ", 1)[1]
                for line in packed.read_text(encoding="utf-8").splitlines():
                    parts = line.split()
                    if len(parts) == 2 and parts[1] == ref_name:
                        return parts[0]
            return None
        return head or None
    except OSError:
        return None


def strategy_commit() -> str:
    """Commit or explicit configuration identifier for the frozen strategy.

    ``STRATEGY_COMMIT`` in the environment wins, so deployed copies outside a
    git checkout record the same value. Otherwise the local git HEAD is read;
    if neither is available the literal ``unknown`` is stored.
    """
    configured = os.getenv("STRATEGY_COMMIT", "").strip()
    if configured:
        return configured
    return _git_head() or "unknown"


def strategy_identity(strategy_name: str | None) -> dict[str, Any]:
    return {
        "strategy_name": strategy_name,
        "strategy_version": strategy_version_for(strategy_name),
        "strategy_commit": strategy_commit(),
    }
