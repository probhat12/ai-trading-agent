"""Read-only news event and collection-status endpoints."""
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Query, Request
from .models import EvidenceStatus, Importance, MarketRisk, NewsCategory

router=APIRouter(prefix="/news",tags=["news"])


@router.get("/events")
async def list_news_events(
    request: Request,
    instrument_id: str | None = Query(None,max_length=200),
    category: NewsCategory | None = None,
    importance: Importance | None = None,
    market_risk: MarketRisk | None = Query(None,alias="risk_level"),
    freshness: str | None = Query(None,pattern="^(fresh|stale)$"),
    evidence_status: EvidenceStatus | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(50,ge=1,le=100),
    offset: int = Query(0,ge=0),
):
    repository=request.app.state.news_repository
    if repository is None:
        raise HTTPException(503,"News storage is unavailable.")
    for value in (since,until):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise HTTPException(422,"News time filters must include a timezone.")
    if since is not None and until is not None and since >= until:
        raise HTTPException(422,"since must be earlier than until.")
    records,total=repository.list_events(now=datetime.now(timezone.utc),
        stale_after_hours=request.app.state.news_settings.stale_after_hours,
        instrument_id=instrument_id,category=category.value if category else None,
        importance=importance.value if importance else None,
        market_risk=market_risk.value if market_risk else None,freshness=freshness,
        evidence_status=evidence_status.value if evidence_status else None,
        since=since,until=until,limit=limit,offset=offset)
    return {"items":[item.model_dump(mode="json") for item in records],"limit":limit,
            "offset":offset,"total":total,"attribution":{"provider":"GDELT Project",
            "url":"https://www.gdeltproject.org/"}}


@router.get("/status")
async def news_status(request: Request):
    repository=request.app.state.news_repository
    if repository is None:
        return {"provider":"gdelt_doc2","enabled":request.app.state.news_settings.enabled,
                "availability":"unavailable","last_attempt_at":None,"last_success_at":None,
                "cached_item_count":0,"result_age_seconds":None,
                "last_error_type":request.app.state.news_startup_error,"next_request_at":None,
                "is_stale":request.app.state.news_settings.enabled,
                "stale_after_seconds":request.app.state.news_settings.stale_after_hours*3600}
    status=repository.provider_status(now=datetime.now(timezone.utc),
                                      enabled=request.app.state.news_settings.enabled,
                                      stale_after_hours=request.app.state.news_settings.stale_after_hours)
    if request.app.state.news_startup_error:
        status["availability"]="unavailable"
        status["last_error_type"]=request.app.state.news_startup_error
    return status
