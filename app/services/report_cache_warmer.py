import logging
import threading
import time
from typing import Optional

logger = logging.getLogger("report-cache-warmer")


class ReportCacheWarmer:
    """
    Lightweight background cache pre-warmer for all 4 Historical Report pages
    (System Health, Cellular, DVR, SLA) + Analytics SLA Tab.
    Runs once shortly after backend startup and refreshes every 150s (before the
    180s cache TTL expires) so users never experience a 5-12s cold load on first open.
    """

    INITIAL_DELAY_SECONDS = 2.0
    REFRESH_INTERVAL_SECONDS = 150.0

    def __init__(self):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._indexes_checked = False

    def _ensure_performance_indexes(self) -> None:
        if self._indexes_checked:
            return
        self._indexes_checked = True
        try:
            from sqlalchemy import text
            from app.core.database import engine

            ddls = [
                (
                    "ix_gth_device_recorded_desc",
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_gth_device_recorded_desc "
                    "ON gateway_telemetry_history (device_id, recorded_at DESC)",
                ),
                (
                    "ix_gia_device_start_desc",
                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_gia_device_start_desc "
                    "ON gateway_incident_alerts (device_id, start_time DESC)",
                ),
            ]
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                for idx_name, ddl in ddls:
                    t0 = time.perf_counter()
                    conn.execute(text(ddl))
                    logger.info(f"[ReportWarmer] Ensured index {idx_name} in {time.perf_counter() - t0:.2f}s")
        except Exception as e:
            logger.warning(f"[ReportWarmer] Index ensure skipped/error: {e}")

    def warm_once(self) -> None:
        self._ensure_performance_indexes()
        t0 = time.perf_counter()
        try:
            from app.services.health_report_service import health_report_service
            from app.services.cellular_report_service import cellular_report_service
            from app.services.dvr_report_service import dvr_report_service
            from app.services.sla_report_service import sla_report_service

            # 1. Warm bulk caches (telemetry gaps, recording spans, alerts) & Report SLA full-fleet cache
            sla_report_service.get_report(page=1, page_size=10)
            if self._stop_event.is_set():
                return
            # 2. Warm Health, Cellular, and DVR report caches (default MTD period)
            health_report_service.get_report(page=1, page_size=10, sort_by="location", sort_dir="asc")
            if self._stop_event.is_set():
                return
            cellular_report_service.get_report(page=1, page_size=10, sort_by="location", sort_dir="asc")
            if self._stop_event.is_set():
                return
            dvr_report_service.get_report(page=1, page_size=10, sort_by="location", sort_dir="asc")
            if self._stop_event.is_set():
                return

            # 3. Warm Analytics page (AIOps Observatory + SLA & Uptime default MTD tab)
            from datetime import datetime, timezone, timedelta
            from app.services.fleet_analytics_service import fleet_analytics_service

            now_utc = datetime.now(timezone.utc)
            now_wib = now_utc.astimezone(timezone(timedelta(hours=7)))
            mtd_start = now_wib.replace(day=1).strftime("%Y-%m-%d")
            mtd_end = now_wib.strftime("%Y-%m-%d")
            cur_bucket_utc = now_utc.strftime("%Y-%m-%d %H:00:00")

            fleet_analytics_service.get_overview(client="all")
            fleet_analytics_service.get_trend(granularity="hour", days=7, client="all")
            fleet_analytics_service.get_incident_trend(granularity="hour", days=7, client="all")
            fleet_analytics_service.get_point_detail(bucket_utc=cur_bucket_utc, granularity="hour", client="all")
            fleet_analytics_service.get_sla_analytics(start_date=mtd_start, end_date=mtd_end, client="all")

            logger.info(f"[ReportWarmer] Pre-warmed all 4 reports + Analytics caches in {time.perf_counter() - t0:.2f}s")
        except Exception as e:
            logger.warning(f"[ReportWarmer] Warm cycle error: {e}")

    def _loop(self) -> None:
        if self._stop_event.wait(self.INITIAL_DELAY_SECONDS):
            return
        while not self._stop_event.is_set():
            self.warm_once()
            self._stop_event.wait(self.REFRESH_INTERVAL_SECONDS)

    def start_background_loop(self) -> None:
        if self._running and self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="ReportCacheWarmerThread", daemon=True)
        self._thread.start()
        self._running = True
        logger.info(
            f"[ReportWarmer] Background warmer started (initial={self.INITIAL_DELAY_SECONDS}s, interval={self.REFRESH_INTERVAL_SECONDS}s)"
        )

    def stop_background_loop(self) -> None:
        self._stop_event.set()
        self._running = False


report_cache_warmer = ReportCacheWarmer()
