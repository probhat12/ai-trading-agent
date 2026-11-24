"""Optional point-in-time external context interface for future experiments."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from typing import Any, Iterable


def _aware_utc(value: datetime, label: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class ExternalContext:
    """One external fact, with an explicit time it became usable."""
    context_id: str
    source: str
    context_type: str
    available_at: datetime
    affected_instruments: tuple[str, ...]
    event_at: datetime | None = None
    sentiment: float | None = None
    confidence: float | None = None
    attributes: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self):
        if not self.context_id or not self.source or not self.context_type:
            raise ValueError("context_id, source, and context_type are required")
        object.__setattr__(self, "available_at", _aware_utc(self.available_at, "available_at"))
        if self.event_at is not None:
            object.__setattr__(self, "event_at", _aware_utc(self.event_at, "event_at"))
        if self.sentiment is not None and not -1 <= self.sentiment <= 1:
            raise ValueError("sentiment must be between -1 and 1")
        if self.confidence is not None and not 0 <= self.confidence <= 1:
            raise ValueError("confidence must be between 0 and 1")
        object.__setattr__(self, "affected_instruments", tuple(sorted(set(self.affected_instruments))))
        object.__setattr__(self, "attributes", tuple(sorted(self.attributes)))

    def to_dict(self) -> dict[str, Any]:
        return {"context_id": self.context_id, "source": self.source, "context_type": self.context_type,
                "available_at": self.available_at.isoformat(),
                "event_at": self.event_at.isoformat() if self.event_at else None,
                "affected_instruments": list(self.affected_instruments), "sentiment": self.sentiment,
                "confidence": self.confidence, "attributes": dict(self.attributes)}


class ContextFeed:
    """Deterministic context collection filtered to facts known at a decision."""
    def __init__(self, events: Iterable[ExternalContext] = ()):
        ordered = sorted(events, key=lambda event: (event.available_at, event.context_id))
        ids = [event.context_id for event in ordered]
        if len(ids) != len(set(ids)):
            raise ValueError("context_id values must be unique")
        rows = [event.to_dict() for event in ordered]
        self._canonical_json = json.dumps(rows, sort_keys=True, separators=(",", ":"),
                                          ensure_ascii=False, allow_nan=False)

    @staticmethod
    def _from_dict(row: dict[str, Any]) -> ExternalContext:
        return ExternalContext(
            context_id=row["context_id"], source=row["source"], context_type=row["context_type"],
            available_at=datetime.fromisoformat(row["available_at"]),
            event_at=datetime.fromisoformat(row["event_at"]) if row["event_at"] else None,
            affected_instruments=tuple(row["affected_instruments"]), sentiment=row["sentiment"],
            confidence=row["confidence"], attributes=tuple(sorted(row["attributes"].items())))

    @property
    def events(self) -> tuple[ExternalContext, ...]:
        # Return detached records so one strategy cannot mutate context seen by another.
        return tuple(self._from_dict(row) for row in json.loads(self._canonical_json))

    def at(self, decision_time: datetime, instrument: str) -> tuple[ExternalContext, ...]:
        decision_time = _aware_utc(decision_time, "decision_time")
        return tuple(self._from_dict(row) for row in json.loads(self._canonical_json)
                     if datetime.fromisoformat(row["available_at"]) <= decision_time
                     and (not row["affected_instruments"] or instrument in row["affected_instruments"]
                          or "*" in row["affected_instruments"]))

    def to_list(self) -> list[dict[str, Any]]:
        return json.loads(self._canonical_json)

    def digest(self) -> str:
        return sha256(self._canonical_json.encode("utf-8")).hexdigest()
