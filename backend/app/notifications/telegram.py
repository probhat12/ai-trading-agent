"""Optional Telegram Bot API sender; credentials are read only from environment."""
from __future__ import annotations
import html, os
import httpx


def format_notification(*,event_type: str,symbol: str,direction: str="",details: dict|None=None) -> str:
    details=details or {}; safe=html.escape(symbol)
    if event_type=="created": return f"{direction} signal: {safe}"
    if event_type=="target_reached": return f"Target reached: {safe} ({details.get('target', 'target 1')})"
    if event_type=="stopped_out":
        suffix="; stop and target touched in the same candle, stop applied conservatively" if details.get("conservative_same_candle_rule") else ""
        return f"Stop-loss reached: {safe}{suffix}"
    if event_type=="invalidated": return f"Signal invalidated: {safe} — {html.escape(str(details.get('reason','')))}"
    if event_type=="daily_summary": return str(details.get("message","Daily signal summary"))
    if event_type=="expired": return f"Signal expired: {safe}"
    return f"Signal update: {safe} ({html.escape(event_type)})"

class TelegramNotifier:
    def __init__(self,repository,*,token=None,chat_id=None,client=None):
        self.repository=repository
        self.token=token or os.getenv("TELEGRAM_BOT_TOKEN")
        self.chat_id=chat_id or os.getenv("TELEGRAM_CHAT_ID")
        self.client=client or httpx.AsyncClient(timeout=10)
        self.owns_client=client is None

    @property
    def configured(self): return self.token_configured and self.chat_configured
    @property
    def token_configured(self): return bool(self.token)
    @property
    def chat_configured(self): return bool(self.chat_id)

    async def dispatch_pending(self,limit=20):
        # Keep durable events queued until enabled and both credentials are available.
        pending=len(self.repository.notification_list(status="pending",limit=limit)[0])
        if not self.repository.notification_settings().get("enabled") or not self.configured:
            return {"sent":0,"failed":0,"pending":pending}
        claimed=self.repository.notification_claim(limit)
        sent=failed=0
        for item in claimed:
            if not self.configured:
                self.repository.notification_finish(item["notification_id"],success=False,error="Telegram credentials are not configured")
                failed+=1; continue
            try:
                response=await self.client.post(f"https://api.telegram.org/bot{self.token}/sendMessage",json={"chat_id":self.chat_id,"text":item["message"],"disable_web_page_preview":True})
                response.raise_for_status()
                payload=response.json()
                if not payload.get("ok"): raise ValueError("Telegram rejected the notification")
                self.repository.notification_finish(item["notification_id"],success=True)
                sent+=1
            except Exception as exc:
                # Do not include URL/token or provider response in persisted errors.
                self.repository.notification_finish(item["notification_id"],success=False,error=type(exc).__name__)
                failed+=1
        return {"sent":sent,"failed":failed}

    async def aclose(self):
        if self.owns_client: await self.client.aclose()
