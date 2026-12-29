import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("SIGNAL_SCHEDULER_ENABLED", "false")
os.environ.setdefault("SIGNAL_DB_PATH", "data/signals.sqlite3")
os.environ.setdefault("AUTH_DB_PATH", "data/auth.sqlite3")
os.environ.setdefault("BILLING_DB_PATH", "data/billing.sqlite3")
os.environ.setdefault("FOREX_REFRESH_SECONDS", "1")
os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("API_RATE_LIMIT_PER_MINUTE", "0")
os.environ.setdefault("AUTH_BOOTSTRAP_USERNAME", "admin")
os.environ.setdefault("AUTH_BOOTSTRAP_PASSWORD", "StagingPass12345!")

from app.main import app
from app.signals.scheduler import SignalScheduler

async def main():
    async with app.router.lifespan_context(app):
        sched = SignalScheduler(
            app.state.signals, app.state.telegram,
            interval_seconds=300, lease_seconds=180,
            forex_refresh_seconds=1.0,
            news_repository=app.state.news_repository,
            news_settings=app.state.news_settings,
            whale_repository=app.state.whale_repository,
            whale_settings=app.state.whale_settings,
            universe=app.state.crypto_universe,
            collection=app.state.market_collection,
            max_concurrency=5,
            signal_cooldown_seconds=0.0,
            prediction_service=app.state.prediction_service,
            prediction_interval_seconds=300.0,
            quote_service=app.state.quote_service,
            perpetual_service=app.state.perpetuals,
            perp_track_enabled=True,
            perp_batch_size=40,
        )
        app.state.scheduler = sched
        for i in range(3):
            print(f"=== cycle {i+1} ===")
            try:
                r = await sched.run_once()
                print("result:", r)
            except Exception as e:
                import traceback; traceback.print_exc()
                print("cycle error:", type(e).__name__, e)
            diag = app.state.signals.latest_scan_diagnostics()
            print("diagnostics summary:", {k: diag.get(k) for k in ("attempted","assets_scanned","actionable","rejected_candidates","unavailable_assets","discovered","supported","skipped_assets","failed_assets","discovery_skipped")} if diag else None)
            res = app.state.signals.latest_scan_results()
            print("scan_results count:", len(res["items"]) if res else 0)
            # rejection reason counts
            reasons = {}
            for item in (res or {}).get("items", []):
                if item.get("status") == "rejected":
                    key = item.get("failed_condition") or item.get("reason") or "unspecified"
                    reasons[key] = reasons.get(key, 0) + 1
            print("top rejection reasons:", sorted(reasons.items(), key=lambda x: -x[1])[:10])
            await asyncio.sleep(1)
        # perp
        ps = sched.last_perp_scan
        if ps:
            print("perp enabled:", ps.get("enabled"), "eligible:", ps.get("eligible"), "assessed:", ps.get("assessed"), "failed:", ps.get("failed"))
            print("perp decision_counts:", ps.get("decision_counts"))
            print("perp provider_errors:", ps.get("provider_errors"))
        print("last_universe:", sched.last_universe)

asyncio.run(main())
