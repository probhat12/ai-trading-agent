import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.news.gdelt_doc import (GDELT_DOC_URL, FetchResult, GDELTDocClient,
                                NewsProviderError, normalize_article)

FIXTURE = Path(__file__).parent / "fixtures/news/gdelt_articles.json"


class Response:
    def __init__(self, status=200, payload=None, body=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.text = body or ""
        self.headers = headers or {}
    def json(self):
        if self._payload is Exception:
            raise ValueError("not json")
        return self._payload


class FakeHTTP:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    async def aclose(self): pass


def test_normalizes_title_url_domain_and_seendate_provenance():
    payload = json.loads(FIXTURE.read_text())
    article = normalize_article(payload["articles"][0])
    assert article.title == "Bitcoin exchange reports a security exploit"
    assert article.canonical_url == "https://publisher.example/bitcoin-exploit"
    assert article.publisher_domain == "publisher.example"
    assert article.gdelt_seen_at.isoformat() == "2026-11-24T12:00:00+00:00"
    assert article.source_published_at is None
    assert article.attribution == "GDELT Project"


@pytest.mark.parametrize("url", ["", "javascript:alert(1)", "https://user:pass@example.com/a", "not a url"])
def test_invalid_article_urls_are_rejected(url):
    with pytest.raises(ValueError):
        normalize_article({"url": url, "title": "Bitcoin news", "seendate": "20261124T120000Z"})


def test_request_is_bounded_and_uses_original_doc_endpoint():
    payload = json.loads(FIXTURE.read_text())
    http = FakeHTTP([Response(payload=payload)])
    client = GDELTDocClient(client=http)
    result = asyncio.run(client.fetch(lookback_hours=24))
    url, kwargs = http.calls[0]
    assert url == GDELT_DOC_URL
    assert kwargs["params"]["mode"] == "ArtList"
    assert kwargs["params"]["format"] == "json"
    assert kwargs["params"]["timespan"] == "24h"
    assert kwargs["params"]["maxrecords"] == 75
    assert len(result.articles) == 1
    assert "content" not in result.articles[0].model_dump()


def test_non_json_and_bad_shape_responses_fail_safely():
    client = GDELTDocClient(client=FakeHTTP([Response(payload=Exception)]), sleeper=lambda _: asyncio.sleep(0))
    with pytest.raises(NewsProviderError) as error:
        asyncio.run(client.fetch())
    assert error.value.error_type == "ProviderFormatError"
    client = GDELTDocClient(client=FakeHTTP([Response(payload={"message": "error"})]), sleeper=lambda _: asyncio.sleep(0))
    with pytest.raises(NewsProviderError) as error:
        asyncio.run(client.fetch())
    assert error.value.error_type == "ProviderFormatError"


def test_429_retry_after_and_bounded_retries():
    payload = json.loads(FIXTURE.read_text())
    http = FakeHTTP([Response(429, headers={"Retry-After": "5"}), Response(payload=payload)])
    delays=[]
    async def sleep(value): delays.append(value)
    result=asyncio.run(GDELTDocClient(client=http,sleeper=sleep).fetch())
    assert len(result.articles) == 1 and delays == [5.0]
    http = FakeHTTP([Response(429, headers={"Retry-After": "120"})])
    with pytest.raises(NewsProviderError) as error:
        asyncio.run(GDELTDocClient(client=http,sleeper=sleep).fetch())
    assert error.value.error_type == "RateLimitError"
    assert error.value.retry_after_seconds == 120
    assert len(http.calls) == 1


def test_timeout_retries_are_bounded_and_spaced():
    payload = json.loads(FIXTURE.read_text())
    http = FakeHTTP([httpx.ReadTimeout("timeout"), Response(payload=payload)])
    delays=[]
    async def sleep(value): delays.append(value)
    result=asyncio.run(GDELTDocClient(client=http,sleeper=sleep).fetch())
    assert len(result.articles) == 1 and delays == [5.0]
    http = FakeHTTP([httpx.ReadTimeout("timeout")] * 3)
    with pytest.raises(NewsProviderError) as error:
        asyncio.run(GDELTDocClient(client=http,sleeper=sleep).fetch())
    assert error.value.error_type == "ProviderTimeout"
    assert len(http.calls) == 3
