"""
Lightweight Event Filtering (Today + Active) & PostgreSQL Snapshot Evidence Helper.
Uses a single indexed non-JSONB query (< 1 ms warm) to attach factual sensor evidence
to historical events from today without ever touching heavy raw_payload JSONB.
"""
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
import logging

logger = logging.getLogger(__name__)
WIB = timezone(timedelta(hours=7))


def filter_today_and_active_events(
    events: List[Dict[str, Any]],
    today_iso: str,
    has_active_issue: bool = False,
) -> List[Dict[str, Any]]:
    """
    Keeps only:
      - Events occurring today (WIB `YYYY-MM-DD == today_iso`)
      - Any currently active incident (e.g., started yesterday/days ago and still ongoing)
    If `has_active_issue` is True and none matched today/active, preserves the single latest
    matching event so an active red/amber banner never shows an empty Events (0) tab.
    """
    if not events:
        return []
    kept = []
    for idx, ev in enumerate(events):
        ev_time = str(ev.get("time") or "")
        is_today = ev_time.startswith(today_iso)
        is_active = bool(ev.get("is_active")) or ev.get("id") == "evt-offline-active"
        if is_today or is_active:
            kept.append(ev)
    if not kept and has_active_issue:
        kept.append(events[0])
    return kept


def attach_db_snapshot_evidence(
    events: List[Dict[str, Any]],
    device_uuid: Any,
    domain: str,
    now_wib: datetime,
    max_events: int = 20,
) -> None:
    """
    For up to `max_events` events missing `evidence`, runs ONE fast indexed non-JSONB query
    on `gateway_telemetry_history` (last 24h) and attaches the nearest factual sensor snapshot
    within +-15 minutes of each event's timestamp.
    """
    if not events or not device_uuid:
        return
    need = [ev for ev in events[:max_events] if not ev.get("evidence") and ev.get("epoch")]
    if not need:
        return

    try:
        from app.core.database import SessionLocal
        from app.models.base_models import GatewayTelemetryHistory

        min_epoch = min(float(ev["epoch"]) for ev in need)
        # Bound query to last 24h (today's live events) so index scan stays < 5 ms
        cutoff_utc = (now_wib - timedelta(hours=24)).astimezone(timezone.utc).replace(tzinfo=None)
        start_utc = max(
            cutoff_utc,
            datetime.fromtimestamp(min_epoch - 900, timezone.utc).replace(tzinfo=None),
        )

        db = SessionLocal()
        try:
            rows = (
                db.query(
                    GatewayTelemetryHistory.recorded_at,
                    GatewayTelemetryHistory.operator,
                    GatewayTelemetryHistory.sim_status,
                    GatewayTelemetryHistory.signal_rsrp,
                    GatewayTelemetryHistory.cellular_ip,
                    GatewayTelemetryHistory.cpu_percent,
                    GatewayTelemetryHistory.temperature_c,
                    GatewayTelemetryHistory.disk_used_percent,
                    GatewayTelemetryHistory.nvr_status,
                    GatewayTelemetryHistory.nvr_recording,
                    GatewayTelemetryHistory.cameras_online,
                    GatewayTelemetryHistory.cameras_total,
                )
                .filter(
                    GatewayTelemetryHistory.device_id == device_uuid,
                    GatewayTelemetryHistory.recorded_at >= start_utc,
                )
                .order_by(GatewayTelemetryHistory.recorded_at.asc())
                .all()
            )
        finally:
            db.close()

        if not rows:
            return

        row_epochs: List[float] = []
        for r in rows:
            dt = r.recorded_at
            ep = (
                dt.replace(tzinfo=timezone.utc).timestamp()
                if dt.tzinfo is None
                else dt.timestamp()
            )
            row_epochs.append(ep)

        for ev in need:
            ev_ep = float(ev["epoch"])
            pos = bisect_left(row_epochs, ev_ep)
            best_idx: Optional[int] = None
            best_diff = 901.0
            for cand in (pos - 1, pos):
                if 0 <= cand < len(row_epochs):
                    diff = abs(row_epochs[cand] - ev_ep)
                    if diff < best_diff:
                        best_diff = diff
                        best_idx = cand
            if best_idx is None:
                continue
            r = rows[best_idx]
            dt = r.recorded_at
            dt_wib = (
                dt.replace(tzinfo=timezone.utc).astimezone(WIB)
                if dt.tzinfo is None
                else dt.astimezone(WIB)
            )
            t_lbl = dt_wib.strftime("%H:%M WIB")

            if domain == "cellular":
                prov = r.operator or "-"
                sim_s = r.sim_status or "-"
                sig_s = f"{int(round(r.signal_rsrp))} dBm" if isinstance(r.signal_rsrp, (int, float)) else "-"
                ip_s = r.cellular_ip or "-"
                ev["evidence"] = f"Snapshot ({t_lbl}): Provider: {prov} • SIM: {sim_s} • Signal: {sig_s} • SIM IP: {ip_s}"
            elif domain == "dvr":
                nvr_s = r.nvr_status or "-"
                rec_s = "On" if r.nvr_recording else "Off"
                cam_on = r.cameras_online if r.cameras_online is not None else "-"
                cam_tot = r.cameras_total if r.cameras_total is not None else "-"
                ev["evidence"] = f"Snapshot ({t_lbl}): NVR: {nvr_s} • Recording: {rec_s} • Cameras: {cam_on}/{cam_tot}"
            else:
                cpu_s = f"{round(float(r.cpu_percent), 1)}%" if isinstance(r.cpu_percent, (int, float)) else "-"
                tmp_s = f"{round(float(r.temperature_c), 1)}°C" if isinstance(r.temperature_c, (int, float)) else "-"
                dsk_s = f"{round(float(r.disk_used_percent), 1)}%" if isinstance(r.disk_used_percent, (int, float)) else "-"
                ev["evidence"] = f"Snapshot ({t_lbl}): CPU: {cpu_s} • Temp: {tmp_s} • Disk /: {dsk_s}"
    except Exception as e:
        logger.debug(f"attach_db_snapshot_evidence failed ({domain}): {e}")
