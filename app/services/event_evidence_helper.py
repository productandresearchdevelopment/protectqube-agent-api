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


def _format_event_duration(total_sec: float) -> str:
    mins = max(1, int(round(total_sec / 60.0)))
    if mins >= 1440:
        d = mins // 1440
        h = (mins % 1440) // 60
        return f"{d}d {h}h" if h else f"{d}d"
    if mins >= 60:
        h = mins // 60
        m = mins % 60
        return f"{h}h {m}m" if m else f"{h}h"
    return f"{mins}m"


def filter_today_and_active_events(
    events: List[Dict[str, Any]],
    today_iso: str,
    has_active_issue: bool = False,
) -> List[Dict[str, Any]]:
    """
    Keeps only:
      - Events occurring today (WIB `YYYY-MM-DD == today_iso`)
      - Cross-midnight resolved events that ended today: clamped cleanly to `today_iso 00:00:00 -> end_time`
        with duration recalculated for today's slice only.
      - Any currently active incident (preserves original start time & total duration).
    If `has_active_issue` is True and none matched today/active, preserves the single latest
    matching event so an active red/amber banner never shows an empty Events (0) tab.
    """
    if not events:
        return []
    midnight_dt: Optional[datetime] = None
    try:
        midnight_dt = datetime.strptime(f"{today_iso} 00:00:00", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        midnight_dt = None

    kept = []
    for ev in events:
        ev_time = str(ev.get("time") or "")
        ev_end = str(ev.get("end_time") or "")
        is_today = ev_time.startswith(today_iso)
        is_active = bool(ev.get("is_active")) or ev.get("id") == "evt-offline-active"
        if is_today or is_active:
            kept.append(ev)
        elif ev_end.startswith(today_iso) and midnight_dt is not None:
            end_dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    end_dt = datetime.strptime(ev_end[:19], fmt)
                    break
                except ValueError:
                    continue
            if end_dt is not None and end_dt > midnight_dt:
                clamped = dict(ev)
                clamped["time"] = f"{today_iso} 00:00:00"
                clamped["end_time"] = ev_end
                clamped["duration"] = _format_event_duration((end_dt - midnight_dt).total_seconds())
                clamped["epoch"] = midnight_dt.replace(tzinfo=WIB).timestamp()
                kept.append(clamped)
    if not kept and has_active_issue:
        kept.append(events[0])
    return kept


def attach_db_snapshot_evidence(
    events: List[Dict[str, Any]],
    device_uuid: Any,
    domain: str,
    now_wib: datetime,
    max_events: int = 20,
    configured_cam_total: Optional[int] = None,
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
                cam_tot = configured_cam_total if configured_cam_total else (r.cameras_total if r.cameras_total is not None else "-")
                if r.cameras_online is not None and isinstance(cam_tot, int):
                    cam_on = min(int(r.cameras_online), cam_tot)
                else:
                    cam_on = r.cameras_online if r.cameras_online is not None else "-"
                ev["evidence"] = f"Snapshot ({t_lbl}): NVR: {nvr_s} • Recording: {rec_s} • Cameras: {cam_on}/{cam_tot}"
            else:
                cpu_s = f"{round(float(r.cpu_percent), 1)}%" if isinstance(r.cpu_percent, (int, float)) else "-"
                tmp_s = f"{round(float(r.temperature_c), 1)}°C" if isinstance(r.temperature_c, (int, float)) else "-"
                dsk_s = f"{round(float(r.disk_used_percent), 1)}%" if isinstance(r.disk_used_percent, (int, float)) else "-"
                ev["evidence"] = f"Snapshot ({t_lbl}): CPU: {cpu_s} • Temp: {tmp_s} • Disk /: {dsk_s}"
    except Exception as e:
        logger.debug(f"attach_db_snapshot_evidence failed ({domain}): {e}")


def fetch_recent_system_logs(
    device_uuid: Any,
    fallback_logs: Optional[List[Dict[str, str]]] = None,
    max_lines: int = 50,
    max_snapshots: int = 12,
) -> List[Dict[str, str]]:
    """
    Merges `recent_system_logs` from the last `max_snapshots` PostgreSQL telemetry rows
    for a single device (uses `(device_id, recorded_at DESC)` index), deduplicates exact
    log lines newest-first, and returns up to `max_lines` (default 50) entries.
    """
    base_logs: List[Dict[str, str]] = list(fallback_logs or [])
    if not device_uuid:
        return base_logs[:max_lines]

    collected: List[Dict[str, str]] = []
    seen = set()

    def _add_line(msg: str) -> bool:
        clean = msg.replace("\x00", "").strip()
        if not clean or clean in seen:
            return False
        seen.add(clean)
        collected.append({"timestamp": "", "message": clean})
        return len(collected) >= max_lines

    for item in base_logs:
        if isinstance(item, dict) and item.get("message"):
            if _add_line(str(item["message"])):
                return collected

    try:
        from app.core.database import SessionLocal
        from app.models.gateway_models import GatewayTelemetryHistory
        import uuid as _uuid

        try:
            u_obj = device_uuid if isinstance(device_uuid, _uuid.UUID) else _uuid.UUID(str(device_uuid))
        except Exception:
            return collected or base_logs[:max_lines]

        db = SessionLocal()
        try:
            rows = (
                db.query(GatewayTelemetryHistory.raw_payload)
                .filter(
                    GatewayTelemetryHistory.device_id == u_obj,
                    GatewayTelemetryHistory.deleted_at.is_(None),
                    GatewayTelemetryHistory.raw_payload.isnot(None),
                )
                .order_by(GatewayTelemetryHistory.recorded_at.desc())
                .limit(max_snapshots)
                .all()
            )
            for (payload,) in rows:
                if not isinstance(payload, dict):
                    continue
                raw_logs = payload.get("recent_system_logs") or payload.get("system_logs") or []
                if isinstance(raw_logs, str):
                    raw_logs = [ln for ln in raw_logs.splitlines() if ln.strip()]
                if not isinstance(raw_logs, list):
                    continue
                for line in reversed(raw_logs):
                    if isinstance(line, str) and _add_line(line):
                        return collected
        finally:
            db.close()
    except Exception as e:
        logger.debug(f"fetch_recent_system_logs failed: {e}")

    return collected if collected else base_logs[:max_lines]
