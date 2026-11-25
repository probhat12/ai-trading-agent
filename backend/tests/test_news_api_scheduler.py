import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app
from conftest import login
from app.news.classifier import classify_title
from app.news.gdelt_doc import FetchResult
from app.news.matching import match_title
from app.news.models import NewsArticle, NewsSettings
from app.news.repository import NewsRepository
from app.news.scheduler import NewsScheduler
from app.signals.models import SignalCreate
from app.signals.repository import SignalRepository
from test_signals import BASE, request


class FakeClient:
    def __init__(self): self.called=asyncio.Event(); self.closed=False; self.calls=0
    async def fetch(self, **kwargs): self.calls+=1; self.called.set(); return FetchResult(())
    async def aclose(self): self.closed=True


def test_news_disabled_by_default_and_status_route(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    monkeypatch.delenv("NEWS_INTELLIGENCE_ENABLED",raising=False)
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED",raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        status=client.get("/news/status")
        assert status.status_code == 200
        assert status.json()["enabled"] is False
        assert status.json()["availability"] == "disabled"
        assert client.get("/news/events").json()["items"] == []
        assert app.state.news_scheduler is None


def test_news_api_filters_pagination_and_never_returns_article_body(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    monkeypatch.delenv("NEWS_INTELLIGENCE_ENABLED",raising=False)
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED",raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        now=datetime.now(timezone.utc)
        repo=app.state.news_repository
        token=repo.acquire_lease("fixture",now=now,lease_seconds=30)
        article=NewsArticle(provider_item_id=None,canonical_url="https://publisher.example/btc",
            title="Bitcoin exchange reports an exploit",publisher_domain="publisher.example",gdelt_seen_at=now)
        item={"news_id":"fixture-news","article":article,"assessment":classify_title(article.title),
              "assets":match_title(article.title),"event_group_id":None}
        assert repo.persist_collection("fixture",token,now=now,items=[item],groups=[])
        response=client.get("/news/events?instrument_id=coingecko%3Abitcoin&risk_level=high&limit=1")
        assert response.status_code == 200
        body=response.json()
        assert body["total"] == 1 and len(body["items"]) == 1
        event=body["items"][0]
        assert event["attribution"] == "GDELT Project"
        assert event["timestamp_provenance"].startswith("gdelt_seendate")
        assert event["assets"][0]["matched_phrase"] == "Bitcoin"
        assert "content" not in event and "article_body" not in event
        assert body["attribution"]["url"] == "https://www.gdeltproject.org/"
        assert client.get("/news/events?since=not-a-time").status_code == 422


def test_bad_news_configuration_fails_closed_without_blocking_app(monkeypatch,tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH",str(tmp_path/"api.sqlite"))
    monkeypatch.setenv("NEWS_INTELLIGENCE_ENABLED","yes")
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED",raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        status=client.get("/news/status").json()
        assert status["enabled"] is False
        assert status["availability"] == "unavailable"
        assert status["last_error_type"] == "InvalidNewsConfiguration"
        assert client.get("/signals/latest").status_code == 200


def test_scheduler_stops_cleanly_and_releases_only_news_lease(tmp_path):
    path=tmp_path/"shared.sqlite"
    signals=SignalRepository(path)
    signals.create_signal(request(),now=BASE)
    news=NewsRepository(path)
    fake=FakeClient()
    scheduler=NewsScheduler(news,NewsSettings(enabled=True),client=fake)
    async def scenario():
        task=asyncio.create_task(scheduler.start())
        await asyncio.wait_for(fake.called.wait(),timeout=2)
        await scheduler.stop()
        await asyncio.wait_for(task,timeout=2)
    asyncio.run(scenario())
    assert fake.closed is False  # injected clients remain caller-owned
    with news._db() as db:
        assert db.execute("SELECT COUNT(*) FROM news_scheduler_leases").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM scheduler_leases").fetchone()[0] == 0
    assert len(signals.list_signals()[0]) == 1


def test_scheduler_lease_prevents_parallel_polling_and_isolates_signal_services(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    client=FakeClient()
    scheduler_a=NewsScheduler(repo,NewsSettings(enabled=True),client=client)
    scheduler_b=NewsScheduler(repo,NewsSettings(enabled=True),client=client)
    async def scenario():
        first=await scheduler_a.run_once()
        second=await scheduler_b.run_once()
        return first,second
    first,second=asyncio.run(scenario())
    assert first["status"] == "completed"
    assert second["status"] == "throttled_or_lease_lost"
    assert client.called.is_set() and client.calls == 1
    assert client.closed is False
    # The news scheduler has no dependency on SignalScheduler or Telegram.
    assert not hasattr(scheduler_a,"notifier")


def test_second_worker_cannot_poll_while_first_request_holds_lease(tmp_path):
    repo=NewsRepository(tmp_path/"news.sqlite")
    class BlockingClient(FakeClient):
        def __init__(self): super().__init__(); self.release=asyncio.Event()
        async def fetch(self, **kwargs):
            self.calls+=1; self.called.set(); await self.release.wait(); return FetchResult(())
    async def scenario():
        client=BlockingClient()
        first=NewsScheduler(repo,NewsSettings(enabled=True),client=client)
        second=NewsScheduler(repo,NewsSettings(enabled=True),client=client)
        running=asyncio.create_task(first.run_once())
        await asyncio.wait_for(client.called.wait(),timeout=2)
        overlap=await second.run_once()
        client.release.set()
        completed=await running
        return overlap,completed,client.calls
    overlap,completed,calls=asyncio.run(scenario())
    assert overlap["status"] == "owned_elsewhere"
    assert completed["status"] == "completed"
    assert calls == 1
