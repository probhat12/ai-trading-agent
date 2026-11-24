"""News ingestion, deterministic grouping and fenced persistence orchestration."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

from .classifier import classify_title
from .gdelt_doc import FetchResult, GDELTDocClient, NewsProviderError
from .matching import match_title
from .models import EvidenceStatus, NewsSettings
from .repository import NewsRepository

_STOPWORDS = {"a", "an", "and", "are", "as", "at", "by", "for", "from", "in", "is", "it", "of", "on", "or", "the", "to", "with", "says"}
_NEGATION = {"no", "not", "denies", "deny", "denied", "false", "debunked", "unfounded"}
_CUES = {"hack", "hacked", "exploit", "breach", "outage", "depeg", "approved", "approval", "rejected", "passed", "failed", "bankrupt", "halted", "suspended"}
_OPPOSITES = ({"approved", "rejected"}, {"approval", "rejected"}, {"passed", "failed"})


def _words(title: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", title.casefold()) if word not in _STOPWORDS}


def _similarity(left: set[str], right: set[str]) -> float:
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _negated_near(title: str, cue: str) -> bool:
    words = re.findall(r"[a-z0-9]+", title.casefold())
    cue_words = cue.split()
    for index in range(len(words)):
        if words[index:index + len(cue_words)] == cue_words:
            nearby = words[max(0, index - 5):index] + words[index + len(cue_words):index + len(cue_words) + 4]
            if any(word in _NEGATION for word in nearby):
                return True
    return False


def _explicit_conflict(left: str, right: str) -> EvidenceStatus | None:
    left_words, right_words = _words(left), _words(right)
    for first, second in _OPPOSITES:
        if (first in left_words and second in right_words) or (second in left_words and first in right_words):
            shared_context=(left_words & right_words) - {first,second}
            if len(shared_context) >= 2:
                return EvidenceStatus.CONFLICTING
    shared_cues = (left_words & right_words) & _CUES
    for cue in sorted(shared_cues):
        left_negative = _negated_near(left, cue)
        right_negative = _negated_near(right, cue)
        if left_negative != right_negative:
            return EvidenceStatus.DISPUTED
    # A denial often uses “denies hack” while the other headline says “was hacked”.
    denial_left = bool(left_words & {"denies", "deny", "denied", "debunked", "false"})
    denial_right = bool(right_words & {"denies", "deny", "denied", "debunked", "false"})
    if denial_left != denial_right and shared_cues & {"hack", "hacked", "exploit", "breach", "outage", "depeg"}:
        return EvidenceStatus.DISPUTED
    return None


def _group_id(kind: EvidenceStatus, words: set[str], assets: set[str]) -> str:
    payload = kind.value + "|" + " ".join(sorted(words)) + "|" + "|".join(sorted(assets))
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


class NewsService:
    def __init__(self, repository: NewsRepository, client: GDELTDocClient,
                 settings: NewsSettings):
        self.repository = repository
        self.client = client
        self.settings = settings

    async def collect_once(self, owner_id: str, lease_token: int, *, now: datetime | None = None) -> dict:
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if not self.repository.begin_attempt(owner_id, lease_token, now=current,
                                             minimum_spacing_seconds=self.settings.refresh_interval_seconds):
            return {"status": "throttled_or_lease_lost", "collected": 0}
        try:
            result = await self.client.fetch(lookback_hours=self.settings.lookback_hours)
            collected_at = datetime.now(timezone.utc)
            processed=[]
            for article in result.articles:
                if article.gdelt_seen_at > collected_at + timedelta(minutes=5):
                    continue
                assessment = classify_title(article.title)
                assets = match_title(article.title)
                identity = article.provider_item_id or article.canonical_url
                news_id = "gdelt_doc2:" + hashlib.sha256(identity.encode()).hexdigest()
                processed.append({"news_id": news_id, "article": article,
                                  "assessment": assessment, "assets": assets,
                                  "event_group_id": None})
            groups = self._groups(processed, collected_at)
            for group in groups:
                for item in processed:
                    if item["news_id"] in group["news_ids"]:
                        item["event_group_id"] = group["group_id"]
            persisted = self.repository.persist_collection(owner_id, lease_token,
                now=collected_at, items=processed, groups=groups,
                malformed_item_count=result.malformed_items + (len(result.articles) - len(processed)))
            return {"status": "completed" if persisted else "lease_lost",
                    "collected": len(processed), "malformed": result.malformed_items}
        except NewsProviderError as exc:
            self.repository.record_failure(owner_id, lease_token, now=datetime.now(timezone.utc),
                error_type=exc.error_type, retry_after_seconds=exc.retry_after_seconds)
            return {"status": "provider_error", "error_type": exc.error_type, "collected": 0}
        except Exception as exc:
            # Persist only the exception class; provider bodies and URLs may contain
            # unsuitable content. A stale owner cannot write even this status row.
            error_type=type(exc).__name__
            self.repository.record_failure(owner_id, lease_token, now=datetime.now(timezone.utc),
                                           error_type=error_type)
            return {"status": "collection_error", "error_type": error_type, "collected": 0}

    def _groups(self, incoming: list[dict], now: datetime) -> list[dict]:
        if not incoming:
            return []
        candidates=self.repository.grouping_candidates(since=now-timedelta(hours=self.settings.lookback_hours))
        combined=[]
        for row in candidates:
            combined.append({"news_id":row["news_id"],"title":row["title"],"category":row["category"],
                             "assets":row["assets"],"is_incoming":False})
        existing_ids={row["news_id"] for row in combined}
        for item in incoming:
            if item["news_id"] not in existing_ids:
                combined.append({"news_id":item["news_id"],"title":item["article"].title,
                    "category":item["assessment"].category.value,
                    "assets":[{"instrument_id":a.instrument_id,"symbol":a.symbol} for a in item["assets"]],
                    "is_incoming":True})
        groups: dict[str, dict] = {}
        for i,left in enumerate(combined):
            for right in combined[i+1:]:
                if not (left["is_incoming"] or right["is_incoming"]):
                    continue
                left_assets={a["instrument_id"] for a in left["assets"]}
                right_assets={a["instrument_id"] for a in right["assets"]}
                shared_assets=left_assets & right_assets
                if not shared_assets:
                    continue
                left_words,right_words=_words(left["title"]),_words(right["title"])
                explicit=_explicit_conflict(left["title"],right["title"])
                similarity=_similarity(left_words,right_words)
                if explicit and similarity >= 0.45:
                    status=explicit
                    common=(left_words & right_words) - _NEGATION
                    rationale="Headlines make an explicit, narrow contradictory claim about the same matched asset; both reports are retained."
                elif similarity >= 0.88 and left["category"] == right["category"]:
                    status=EvidenceStatus.RELATED
                    common=left_words & right_words
                    rationale="Near-identical titles from separate article URLs are grouped as likely syndicated coverage; this does not add independent corroboration."
                else:
                    continue
                gid=_group_id(status,common,shared_assets)
                group=groups.setdefault(gid,{"group_id":gid,"evidence_status":status.value,
                    "rationale":rationale,"news_ids":set()})
                group["news_ids"].update((left["news_id"],right["news_id"]))
        return [{**group,"news_ids":sorted(group["news_ids"])} for group in groups.values()]
