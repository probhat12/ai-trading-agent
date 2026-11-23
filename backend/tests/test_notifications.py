import asyncio
from datetime import datetime, timezone
import httpx
import pytest
from app.notifications.telegram import TelegramNotifier, format_notification
from app.signals.repository import SignalRepository
from test_signals import request

BASE=datetime(2026,1,1,tzinfo=timezone.utc)

def test_telegram_message_formatting_escapes_symbols_and_applies_conservative_result():
    assert format_notification(event_type="created",symbol="<BTC>",direction="LONG")=="LONG signal: &lt;BTC&gt;"
    message=format_notification(event_type="stopped_out",symbol="BTC/USDT",details={"conservative_same_candle_rule":True})
    assert "stop and target touched" in message and "conservatively" in message

def test_outbox_deduplicates_sends_and_signal_survives_notification_failure(tmp_path):
    async def run():
        repo=SignalRepository(tmp_path/"db.sqlite"); repo.set_notification_settings(enabled=True)
        record=repo.create_signal(request(),now=BASE)
        seen=[]
        async def handler(req):
            seen.append(req)
            return httpx.Response(500,json={"ok":False})
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        bot=TelegramNotifier(repo,token="test-token",chat_id="test-chat",client=client)
        first=await bot.dispatch_pending()
        again=await bot.dispatch_pending()
        assert first=={"sent":0,"failed":1} and again=={"sent":0,"failed":0}
        assert repo.get_signal(record.signal_id) is not None and len(seen)==1
        await client.aclose()
    asyncio.run(run())

def test_notification_claim_recovery_does_not_repeat_ambiguous_send(tmp_path):
    path=tmp_path/"db.sqlite"; repo=SignalRepository(path); repo.set_notification_settings(enabled=True)
    repo.create_signal(request(),now=BASE)
    claimed=repo.notification_claim()
    assert len(claimed)==1
    restarted=SignalRepository(path)
    assert restarted.notification_claim()==[]
    with restarted._db() as db:
        status=db.execute("SELECT status FROM notification_outbox").fetchone()[0]
    assert status=="unknown"

def test_daily_summary_is_deduplicated_and_settings_persist(tmp_path):
    path=tmp_path/"db.sqlite"; repo=SignalRepository(path)
    assert repo.set_notification_settings(enabled=True)=={"enabled":True,"wait_enabled":False}
    restarted=SignalRepository(path)
    summary=restarted.summary("2026-01-01")
    assert summary["LONG"]==0 and summary["active"]==0
    assert restarted.queue_daily_summary(date_key="2026-01-01",summary=summary,now=BASE)
    assert not restarted.queue_daily_summary(date_key="2026-01-01",summary=summary,now=BASE)


def test_missing_telegram_configuration_keeps_notifications_pending(tmp_path):
    async def run():
        repo=SignalRepository(tmp_path/"db.sqlite"); repo.set_notification_settings(enabled=True)
        record=repo.create_signal(request(),now=BASE)
        bot=TelegramNotifier(repo,token=None,chat_id=None)
        result=await bot.dispatch_pending()
        assert result["pending"]==1
        rows,total=repo.notification_list(status="pending")
        assert total==1 and rows[0]["signal_id"]==record.signal_id
    asyncio.run(run())


@pytest.mark.integration
def test_telegram_bot_delivery_optional(tmp_path):
    import os, pytest
    if os.getenv("RUN_TELEGRAM_INTEGRATION")!="1": pytest.skip("set RUN_TELEGRAM_INTEGRATION=1 with Telegram test credentials to send a test message")
    token=os.getenv("TELEGRAM_BOT_TOKEN");chat=os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat: pytest.skip("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required")
    async def run():
        repo=SignalRepository(tmp_path/"telegram-integration.sqlite3")
        repo.set_notification_settings(enabled=True)
        repo.create_signal(request(),now=BASE)
        bot=TelegramNotifier(repo,token=token,chat_id=chat)
        try: assert (await bot.dispatch_pending())["sent"]==1
        finally: await bot.aclose()
    asyncio.run(run())


def test_disabling_notifications_suppresses_queued_messages(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite"); repo.set_notification_settings(enabled=True)
    repo.create_signal(request(),now=BASE)
    repo.set_notification_settings(enabled=False)
    _,total=repo.notification_list(status="pending")
    rows,_=repo.notification_list(status="suppressed")
    assert total==0 and len(rows)==1
