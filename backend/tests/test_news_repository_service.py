import asyncio
from datetime import datetime, timedelta, timezone

from app.news.classifier import classify_title
from app.news.gdelt_doc import FetchResult
from app.news.matching import match_title
from app.news.models import NewsArticle, NewsSettings
from app.news.repository import NewsRepository
from app.news.service import NewsService


def processed(title, url, *, now=None, provider_id=None):
    seen=now or datetime.now(timezone.utc)
    article=NewsArticle(provider_item_id=provider_id,canonical_url=url,title=title,
        publisher_domain="publisher.example",gdelt_seen_at=seen)
    return {"news_id":"id:"+(provider_id or url),"article":article,
            "assessment":classify_title(title),"assets":match_title(title),"event_group_id":None}


def test_news_migration_is_namespaced_and_additive(tmp_path):
    db=tmp_path/"shared.sqlite"
    import sqlite3
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE signals(signal_id TEXT PRIMARY KEY, sentinel TEXT)")
        con.execute("INSERT INTO signals VALUES('keep','untouched')")
    repo=NewsRepository(db)
    repo=NewsRepository(db)
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT sentinel FROM signals WHERE signal_id='keep'").fetchone()[0] == "untouched"
        names={row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "news_items" in names and "news_scheduler_leases" in names
    assert "signal_events" not in names


def test_lease_election_expiry_and_stale_owner_fencing(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    now=datetime.now(timezone.utc)
    token_a=repo.acquire_lease("a",now=now,lease_seconds=10)
    assert token_a == 1
    assert repo.acquire_lease("b",now=now+timedelta(seconds=5),lease_seconds=10) is None
    token_b=repo.acquire_lease("b",now=now+timedelta(seconds=11),lease_seconds=10)
    assert token_b == 2
    article=processed("Bitcoin exchange hack reported", "https://publisher.example/a",now=now)
    assert not repo.persist_collection("a",token_a,now=now+timedelta(seconds=12),items=[article],groups=[])
    assert repo.persist_collection("b",token_b,now=now+timedelta(seconds=12),items=[article],groups=[])
    repo.release_lease("a",token_a)
    assert repo.acquire_lease("c",now=now+timedelta(seconds=13),lease_seconds=10) is None


def test_deduplication_overlapping_window_and_restart(tmp_path):
    path=tmp_path/"news.sqlite"
    repo=NewsRepository(path)
    now=datetime.now(timezone.utc)
    token=repo.acquire_lease("worker-a",now=now,lease_seconds=180)
    item=processed("Bitcoin exchange reports a security exploit", "https://publisher.example/story?utm_source=a",
                    now=now,provider_id="article-7")
    assert repo.persist_collection("worker-a",token,now=now,items=[item],groups=[])
    duplicate=processed("Bitcoin exchange reports a security exploit", "https://publisher.example/story?utm_source=b",
                        now=now+timedelta(minutes=1),provider_id="article-7")
    assert repo.persist_collection("worker-a",token,now=now+timedelta(minutes=1),items=[duplicate],groups=[])
    reopened=NewsRepository(path)
    events,total=reopened.list_events(now=now+timedelta(minutes=1),stale_after_hours=24)
    assert total == 1 and len(events) == 1
    assert events[0].original_url == "https://publisher.example/story?utm_source=a"
    assert events[0].source_published_at is None
    assert events[0].timestamp_provenance.startswith("gdelt_seendate")
    assert events[0].freshness_status.value == "fresh"


def test_stale_filter_and_failed_fetch_preserve_last_known_items(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    now=datetime.now(timezone.utc)
    token=repo.acquire_lease("worker",now=now,lease_seconds=180)
    old=processed("Bitcoin exchange reports a hack", "https://publisher.example/old",
                  now=now-timedelta(hours=30))
    repo.persist_collection("worker",token,now=now,items=[old],groups=[])
    assert repo.record_failure("worker",token,now=now+timedelta(seconds=1),error_type="ProviderTimeout")
    events,total=repo.list_events(now=now,stale_after_hours=24,freshness="stale")
    assert total == 1 and events[0].freshness_status.value == "stale"
    status=repo.provider_status(now=now+timedelta(seconds=2),enabled=True)
    assert status["availability"] == "degraded"
    assert status["cached_item_count"] == 1
    assert status["last_error_type"] == "ProviderTimeout"


def test_event_list_filters_and_freshness_total_respect_pagination(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    now=datetime.now(timezone.utc)
    token=repo.acquire_lease("worker",now=now,lease_seconds=180)
    recent=processed("Bitcoin exchange reports exploit", "https://publisher.example/recent",now=now)
    old=processed("Ethereum regulatory lawsuit filed", "https://publisher.example/old",now=now-timedelta(days=2))
    repo.persist_collection("worker",token,now=now,items=[recent,old],groups=[])
    rows,total=repo.list_events(now=now,stale_after_hours=24,instrument_id="coingecko:bitcoin",market_risk="high",limit=1)
    assert total == 1 and len(rows) == 1
    rows,total=repo.list_events(now=now,stale_after_hours=24,freshness="stale",limit=1)
    assert total == 1 and len(rows) == 1 and rows[0].freshness_status.value == "stale"


class FakeClient:
    def __init__(self, results): self.results=list(results); self.calls=0
    async def fetch(self, **kwargs): self.calls+=1; return self.results.pop(0)
    async def aclose(self): pass


def test_cache_throttle_and_service_reuses_overlapping_results_after_restart(tmp_path):
    path=tmp_path/"news.sqlite"
    repo=NewsRepository(path)
    start=datetime.now(timezone.utc)
    article=processed("Bitcoin exchange reports exploit", "https://publisher.example/story",
                      now=start-timedelta(minutes=1),provider_id="story-1")["article"]
    client=FakeClient([FetchResult((article,)),FetchResult((article,))])
    settings=NewsSettings(enabled=True,refresh_interval_seconds=60,lookback_hours=24,stale_after_hours=24)
    token=repo.acquire_lease("worker-a",now=start,lease_seconds=180)
    service=NewsService(repo,client,settings)
    first=asyncio.run(service.collect_once("worker-a",token,now=start))
    throttled=asyncio.run(service.collect_once("worker-a",token,now=start+timedelta(seconds=2)))
    assert first["status"] == "completed" and throttled["status"] == "throttled_or_lease_lost"
    assert client.calls == 1
    # Simulate a process restart and expired-lease takeover. The 24-hour overlap
    # re-sees the same provider ID; it remains one stored article.
    restart_at=start+timedelta(seconds=181)
    repo2=NewsRepository(path)
    token2=repo2.acquire_lease("worker-b",now=restart_at,lease_seconds=180)
    assert token2 == token+1
    service2=NewsService(repo2,client,settings)
    second=asyncio.run(service2.collect_once("worker-b",token2,now=restart_at))
    assert second["status"] == "completed"
    assert repo2.list_events(now=restart_at,stale_after_hours=24)[1] == 1


def test_related_stories_and_explicit_conflicts_are_grouped_conservatively(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    service=NewsService(repo,FakeClient([]),NewsSettings())
    now=datetime.now(timezone.utc)
    related=[processed("Bitcoin exchange reports a security exploit",f"https://one.example/{i}",now=now) for i in (1,2)]
    groups=service._groups(related,now)
    assert len(groups) == 1 and groups[0]["evidence_status"] == "related"
    assert len(groups[0]["news_ids"]) == 2
    disputed=[processed("Solana network hack confirmed by team","https://a.example/hack",now=now),
              processed("Team denies Solana network hack","https://b.example/hack",now=now)]
    groups=service._groups(disputed,now)
    assert len(groups) == 1 and groups[0]["evidence_status"] == "disputed"
    conflicting=[processed("Bitcoin ETF proposal approved","https://a.example/vote",now=now),
                 processed("Bitcoin ETF proposal rejected","https://b.example/vote",now=now)]
    groups=service._groups(conflicting,now)
    assert len(groups) == 1 and groups[0]["evidence_status"] == "conflicting"
    unrelated=[processed("Bitcoin exchange reports exploit","https://a.example/a",now=now),
               processed("Bitcoin market outlook remains stable","https://b.example/b",now=now)]
    assert service._groups(unrelated,now) == []


def test_stale_items_are_retained_until_ninety_day_metadata_retention(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    now=datetime.now(timezone.utc)
    token=repo.acquire_lease("worker",now=now,lease_seconds=180)
    stale=processed("Bitcoin exchange reports a hack","https://publisher.example/stale",
                    now=now-timedelta(days=2))
    expired=processed("Ethereum lawsuit filed","https://publisher.example/expired",
                      now=now-timedelta(days=91))
    repo.persist_collection("worker",token,now=now,items=[stale,expired],groups=[])
    rows,total=repo.list_events(now=now,stale_after_hours=24)
    assert total == 1 and rows[0].freshness_status.value == "stale"


def test_provider_status_marks_missing_and_old_success_stale(tmp_path):
    from datetime import datetime, timedelta, timezone
    repo = NewsRepository(tmp_path / "news.sqlite")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    status = repo.provider_status(now=now, enabled=True, stale_after_hours=24)
    assert status["is_stale"] is True
    assert status["result_age_seconds"] is None
    status = repo.provider_status(now=now, enabled=False, stale_after_hours=24)
    assert status["is_stale"] is False
