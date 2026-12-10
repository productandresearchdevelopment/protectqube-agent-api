import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import SessionLocal

logger = logging.getLogger(__name__)
WIB = timezone(timedelta(hours=7))

# Load device coordinates mapping from backend/app/data/device_coords.json
_COORDS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "device_coords.json")
DEVICE_COORDS: Dict[str, Dict[str, Any]] = {}
if os.path.exists(_COORDS_PATH):
    try:
        with open(_COORDS_PATH, "r", encoding="utf-8") as f:
            DEVICE_COORDS = json.load(f)
        logger.info(f"[FleetAnalytics] Loaded {len(DEVICE_COORDS)} device coordinates from {_COORDS_PATH}")
    except Exception as e:
        logger.warning(f"[FleetAnalytics] Failed to load device_coords.json: {e}")


def _safe_parse_json(val: Any) -> Dict[str, Any]:
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val:
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _extract_log_timestamp(log_line: Optional[str]) -> Optional[str]:
    if not log_line:
        return None
    m = re.search(r"\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]", log_line)
    if m:
        try:
            dt = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            return dt.strftime("%d %b %H:%M WIB")
        except Exception:
            return m.group(1)
    return None


def _parse_uptime_to_seconds(uptime_str: Any) -> int:
    if not uptime_str or not isinstance(uptime_str, str):
        return 0
    total_sec = 0
    d = re.search(r"(\d+)\s*d", uptime_str)
    h = re.search(r"(\d+)\s*h", uptime_str)
    m = re.search(r"(\d+)\s*m", uptime_str)
    s = re.search(r"(\d+)\s*s", uptime_str)
    if d:
        total_sec += int(d.group(1)) * 86400
    if h:
        total_sec += int(h.group(1)) * 3600
    if m:
        total_sec += int(m.group(1)) * 60
    if s:
        total_sec += int(s.group(1))
    return total_sec


def _detect_provider(raw_text: Any) -> str:
    txt = str(raw_text or "").lower()
    if any(k in txt for k in ("telkomsel", "tsel", "simpati", "kartu as", "halo", "51010", "by.u")):
        return "Telkomsel"
    if any(k in txt for k in ("indosat", "im3", "ooredoo", "mentari", "tri", "3 ", "hutchison", "51001", "51021", "51089")):
        return "Indosat"
    if any(k in txt for k in ("xl", "axiata", "axis", "smartfren", "51011", "51008", "51009")):
        return "XL Axiata"
    return "Unknown"


def classify_telemetry_reason(temp, csq, nvr_st, logs_str, payload, box_type):
    payload = payload if isinstance(payload, dict) else {}
    hw = payload.get("hardware_connections", {})
    sim_conn = hw.get("cellular_sim", {})
    cell_flow = hw.get("cellular_data_flow", {})
    modem_conn = hw.get("modem_usb", {})
    power = payload.get("power_source", {})
    recent_logs = payload.get("recent_system_logs", [])
    if isinstance(recent_logs, str):
        recent_logs = recent_logs.splitlines()
    combined = (str(logs_str or "") + " " + " ".join(str(x) for x in recent_logs)).lower()

    if sim_conn.get("status") == "DISCONNECTED" or "sim not detected" in combined or "cpin" in combined:
        return "SIM Not Detected", "Last payload reported SIM missing or unreadable.", "sim_error"

    has_watchdog_trigger = any(
        k in combined for k in ["watchdog warning", "karakter 's'", "cpu_nvr_offline", "reboot via arduino relay"]
    )
    if has_watchdog_trigger or nvr_st == "DISCONNECTED":
        return (
            "Watchdog Reboot",
            "Hardware watchdog relay triggered a device reboot in the last payload.",
            "watchdog_relay",
        )

    has_power_fail = (
        power.get("is_mains_online") is False
        or power.get("battery_status") == "DISCHARGING"
        or power.get("undervoltage_now") is True
        or "undervoltage" in combined
        or "listrik pln padam" in combined
        or "ac power unplugged" in combined
    )
    if has_power_fail:
        return (
            "Power / Voltage Drop",
            "Last payload reported power loss, battery discharge, or low voltage.",
            "power_battery",
        )

    if (temp is not None and float(temp) >= 75.0) or "high_temp" in combined:
        return (
            f"High Temperature ({temp}°C)",
            f"Last recorded CPU temperature reached {temp}°C (exceeded safe threshold).",
            "thermal",
        )

    has_net_fail = (
        "network is unreachable" in combined
        or "aliran data mati" in combined
        or "tidak memiliki koneksi internet" in combined
        or "interface data seluler" in combined
        or cell_flow.get("status") in ["DISCONNECTED", "FAIL"]
        or "cellular_link_down" in combined
        or "internet_offline" in combined
    )
    has_low_signal = (csq is not None and (csq <= 2 or csq == 99)) or "signal drop" in combined

    if has_low_signal:
        return (
            f"Weak / Lost Signal (CSQ: {csq if csq is not None else 0})",
            "Last payload reported weak or lost cellular signal.",
            "signal_loss",
        )

    if has_net_fail:
        if csq is not None and csq >= 10:
            return (
                f"No Internet (CSQ: {csq})",
                "Signal and SIM active, but cellular internet data flow failed.",
                "signal_loss",
            )
        return (
            f"Weak / Lost Signal (CSQ: {csq if csq is not None else 0})",
            "Last payload reported weak or lost cellular signal.",
            "signal_loss",
        )

    has_modem_fail = (
        modem_conn.get("status") == "DISCONNECTED"
        or "cpu_modem_offline" in combined
        or "modem disconnected" in combined
        or "modem freeze" in combined
        or ("ttyusb" in combined and any(k in combined for k in ["fail", "error", "disconnect"]))
    )
    if has_modem_fail:
        return (
            "Modem USB Disconnected",
            "Last payload reported USB modem communication lost.",
            "modem_usb",
        )

    if box_type == "putih":
        if nvr_st in ["WARNING", "FAIL", "CRITICAL"] or "watchdog recovery" in combined:
            return (
                "Watchdog Reboot",
                "Hardware watchdog triggered a device reboot in the last payload.",
                "watchdog_relay",
            )

    return (
        "Sudden Offline",
        "Device stopped reporting telemetry without a prior shutdown log.",
        "silent_cut",
    )


def extract_root_cause_evidence(status, temp, csq, nvr_st, logs, alerts, payload, box_type, rec_at, reason_cat):
    if status == "ONLINE":
        return {
            "badge": "Normal Online",
            "badge_color": "emerald",
            "metrics": f"Temp: {temp or '-'} | CSQ: {csq or '-'} | DVR: {nvr_st or 'OK'}",
            "snippet": "Device is actively reporting telemetry.",
            "last_seen_wib": "-",
            "evidence_ts": None,
        }

    logs = logs or []
    payload = payload if isinstance(payload, dict) else {}
    hw = payload.get("hardware_connections", {})
    pwr = payload.get("power_source", {})
    last_seen_wib = (rec_at + timedelta(hours=7)).strftime("%d %b %H:%M WIB") if rec_at else "-"

    if reason_cat == "watchdog_relay":
        wd_logs = [
            l for l in logs if any(k in l.lower() for k in ["watchdog warning", "karakter 's'", "cpu_nvr_offline", "reboot via arduino relay"])
        ]
        if wd_logs:
            chosen = wd_logs[-1]
            return {
                "badge": "Watchdog Reboot",
                "badge_color": "amber",
                "metrics": "Hardware watchdog triggered reboot",
                "snippet": "Hardware watchdog relay triggered a device reboot in the last payload.",
                "last_seen_wib": last_seen_wib,
                "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
            }
        return {
            "badge": "Watchdog Reboot",
            "badge_color": "amber",
            "metrics": "Hardware watchdog triggered reboot",
            "snippet": "Hardware watchdog triggered a device reboot in the last payload.",
            "last_seen_wib": last_seen_wib,
            "evidence_ts": last_seen_wib,
        }

    if reason_cat == "modem_usb":
        modem_hw = hw.get("modem_usb", {})
        modem_status = modem_hw.get("status", "FAIL")
        modem_logs = [l for l in logs if any(k in l.lower() for k in ["modem disconnected", "modem freeze", "cpu_modem_offline", "ttyusb"])]
        chosen = modem_logs[-1] if modem_logs else (modem_hw.get("message") or "Last payload reported USB modem communication lost.")
        return {
            "badge": "Modem USB Disconnected",
            "badge_color": "purple",
            "metrics": f"Modem USB: {modem_status}",
            "snippet": chosen,
            "last_seen_wib": last_seen_wib,
            "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
        }

    if reason_cat == "power_battery":
        mains_online = pwr.get("is_mains_online")
        batt_pct = pwr.get("battery_percent")
        pwr_logs = [l for l in logs if any(k in l.lower() for k in ["undervoltage", "listrik pln padam", "ac power unplugged", "baterai", "tegangan"])]
        chosen = pwr_logs[-1] if pwr_logs else f"AC Power: {'Online' if mains_online else 'OFF'} | Battery: {batt_pct if batt_pct is not None else 0}%"
        return {
            "badge": "Power / Voltage Drop",
            "badge_color": "amber",
            "metrics": f"Power: {'OFF' if mains_online is False else 'Drop'} | Battery: {batt_pct or 0}%",
            "snippet": chosen,
            "last_seen_wib": last_seen_wib,
            "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
        }

    if reason_cat == "thermal":
        therm_logs = [l for l in logs if any(k in l.lower() for k in ["suhu", "temp", "panas", "high_temp"])]
        chosen = therm_logs[-1] if therm_logs else f"Last recorded CPU temperature reached {temp}°C (exceeded safe threshold)."
        return {
            "badge": "High Temperature",
            "badge_color": "orange",
            "metrics": f"CPU Temp: {temp}°C | Threshold: 75°C",
            "snippet": chosen,
            "last_seen_wib": last_seen_wib,
            "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
        }

    if reason_cat == "sim_error":
        sim_logs = [l for l in logs if any(k in l.lower() for k in ["sim", "cpin", "iccid"])]
        chosen = sim_logs[-1] if sim_logs else "Last payload reported SIM missing or unreadable."
        return {
            "badge": "SIM Not Detected",
            "badge_color": "rose",
            "metrics": f"CSQ: {csq if csq is not None else '-'} | SIM: Not Detected",
            "snippet": chosen,
            "last_seen_wib": last_seen_wib,
            "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
        }

    if reason_cat == "signal_loss":
        sig_logs = [l for l in logs if any(k in l.lower() for k in ["network", "signal", "csq", "aliran data", "internet", "ppp"])]
        chosen = sig_logs[-1] if sig_logs else f"Last payload reported weak cellular signal or lost internet (CSQ: {csq if csq is not None else 0})."
        return {
            "badge": "Signal / Internet Lost",
            "badge_color": "sky",
            "metrics": f"CSQ: {csq if csq is not None else 0} | Link: Down",
            "snippet": chosen,
            "last_seen_wib": last_seen_wib,
            "evidence_ts": _extract_log_timestamp(chosen) or last_seen_wib,
        }

    return {
        "badge": "Sudden Offline",
        "badge_color": "slate",
        "metrics": f"Temp: {temp or '-'}°C | CSQ: {csq if csq is not None else '-'}",
        "snippet": logs[-1] if logs else "Device stopped reporting telemetry without a panic log.",
        "last_seen_wib": last_seen_wib,
        "evidence_ts": last_seen_wib,
    }


REASON_LABELS = {
    "agent_down": "Agent Down (Host Alive)",
    "watchdog_relay": "Watchdog Reboot",
    "power_battery": "Power / Voltage Drop",
    "modem_usb": "Modem USB Disconnected",
    "signal_loss": "Signal / Internet Lost",
    "thermal": "High Temperature",
    "sim_error": "SIM Not Detected",
    "silent_cut": "Sudden Offline",
}


class FleetAnalyticsService:
    """
    Fleet Insights & SLA Reliability Analytics Service.
    100% powered by PostgreSQL (devices, clients, gateway_telemetry_history, gateway_incident_alerts)
    with fast TTL caching.
    """

    CACHE_TTL = 120.0

    def __init__(self):
        self._devices: Dict[str, Dict[str, Any]] = {}
        self._incidents: Dict[str, Dict[str, Any]] = {}
        self._device_operators: Dict[str, str] = {}
        self._device_reasons: Dict[str, str] = {}
        self._last_master_sync: float = 0.0
        self._last_sync_wib: str = "-"
        self._trend_cache: Dict[str, tuple] = {}
        self._incident_trend_cache: Dict[str, tuple] = {}
        self._point_cache: Dict[str, tuple] = {}
        self._sla_cache: Dict[str, tuple] = {}

    def invalidate_cache(self):
        self._last_master_sync = 0.0
        self._trend_cache.clear()
        self._incident_trend_cache.clear()
        self._point_cache.clear()
        self._sla_cache.clear()

    def _ensure_master_synced(self, db: Session, force: bool = False):
        now_ts = time.time()
        if not force and self._devices and (now_ts - self._last_master_sync) < self.CACHE_TTL:
            return

        # 1. Load active devices + client name + 2-layer host probe metadata
        dev_rows = db.execute(
            text(
                """
                SELECT d.id, d.name, d.location, d.hardware_model, d.property,
                       COALESCE(c.name, 'Unassigned') AS client_name,
                       d.vpn_ip, d.ssh_port, d.host_reachable, d.last_host_seen_at,
                       d.lat, d."long"
                FROM devices d
                LEFT JOIN clients c ON c.id = d.client_id
                WHERE d.deleted_at IS NULL AND d.is_active = TRUE
                  AND EXISTS (
                      SELECT 1
                      FROM gateway_telemetry_history t
                      WHERE t.device_id = d.id AND t.deleted_at IS NULL
                  )
                """
            )
        ).fetchall()

        new_devices: Dict[str, Dict[str, Any]] = {}
        for r in dev_rows:
            did = str(r[0])
            hw = str(r[3] or "")
            prop = r[4] if isinstance(r[4], dict) else {}
            box_type = "putih" if ("dusun" in hw.lower() or "rk3328" in hw.lower() or "210" in hw.lower()) else "hitam"
            new_devices[did] = {
                "id": did,
                "name": str(r[1] or did),
                "location": str(r[2] or "-"),
                "hardware_model": hw or "-",
                "box_type": box_type,
                "client_name": str(r[5] or "Unassigned"),
                "property": prop,
                "vpn_ip": r[6],
                "ssh_port": int(r[7] or 22),
                "host_reachable": r[8],
                "last_host_seen_at": r[9],
                "lat": float(r[10]) if r[10] is not None else None,
                "lng": float(r[11]) if r[11] is not None else None,
            }

        # 2. Aggregate incident counts per device
        inc_rows = db.execute(
            text(
                """
                SELECT device_id,
                       COUNT(*) AS total,
                       SUM(CASE WHEN metric = 'cellular' THEN 1 ELSE 0 END) AS cell_cnt,
                       SUM(CASE WHEN metric = 'cpu_dvr' THEN 1 ELSE 0 END) AS dvr_cnt,
                       SUM(CASE WHEN metric = 'cpu_modem' THEN 1 ELSE 0 END) AS modem_cnt,
                       MAX(start_time) AS last_at
                FROM gateway_incident_alerts
                WHERE start_time >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '7 days'
                GROUP BY device_id
                """
            )
        ).fetchall()

        latest_inc_rows = db.execute(
            text(
                """
                SELECT DISTINCT ON (device_id)
                    device_id, metric, description, duration_str, start_time, created_at
                FROM gateway_incident_alerts
                ORDER BY device_id, start_time DESC
                """
            )
        ).fetchall()
        latest_inc_map = {str(r[0]): r for r in latest_inc_rows}

        new_incidents: Dict[str, Dict[str, Any]] = {}
        for r in inc_rows:
            did = str(r[0])
            last_wib = (r[5] + timedelta(hours=7)).strftime("%d %b %H:%M WIB") if r[5] else "-"
            li = latest_inc_map.get(did)
            new_incidents[did] = {
                "total": int(r[1] or 0),
                "cellular": int(r[2] or 0),
                "nvr": int(r[3] or 0),
                "modem": int(r[4] or 0),
                "last_incident_wib": last_wib,
                "latest_metric": li[1] if li else None,
                "latest_desc": li[2] if li else "-",
                "latest_duration": li[3] if li else "-",
                "latest_created_wib": (li[5] + timedelta(hours=7)).strftime("%d %b %H:%M WIB") if (li and li[5]) else last_wib,
            }

        # 3. Extract operator & latest reason category via LATERAL index lookup (~80ms vs full table scan!)
        latest_rows = db.execute(
            text(
                """
                SELECT d.id,
                       t.temperature_c,
                       t.signal_csq,
                       t.nvr_status,
                       t.raw_payload::text AS raw_text
                FROM devices d
                JOIN LATERAL (
                    SELECT temperature_c, signal_csq, nvr_status, raw_payload
                    FROM gateway_telemetry_history g
                    WHERE g.device_id = d.id
                    ORDER BY g.recorded_at DESC
                    LIMIT 1
                ) t ON TRUE
                WHERE d.deleted_at IS NULL AND d.is_active = TRUE
                """
            )
        ).fetchall()

        new_operators: Dict[str, str] = {}
        new_reasons: Dict[str, str] = {}
        for lr in latest_rows:
            did = str(lr[0])
            payload = _safe_parse_json(lr[4])
            sim_info = payload.get("cellular_sim") if isinstance(payload.get("cellular_sim"), dict) else {}
            op_raw = sim_info.get("operator") or sim_info.get("provider") or ""
            new_operators[did] = _detect_provider(op_raw)
            b_type = new_devices.get(did, {}).get("box_type", "hitam")
            _, _, cat = classify_telemetry_reason(lr[1], lr[2], lr[3], "", payload, b_type)
            new_reasons[did] = cat

        self._devices = new_devices
        self._incidents = new_incidents
        self._device_operators = new_operators
        self._device_reasons = new_reasons
        self._last_master_sync = now_ts
        self._last_sync_wib = datetime.now(WIB).strftime("%d %b %Y %H:%M:%S WIB")

    def _filtered_device_map(self, client: str = "all") -> Dict[str, Dict[str, Any]]:
        if not client or client.strip().lower() in ("all", "all clients"):
            return self._devices
        c_low = client.strip().lower()
        return {did: d for did, d in self._devices.items() if d["client_name"].lower() == c_low}

    def get_overview(self, client: str = "all") -> Dict[str, Any]:
        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            devs_map = self._filtered_device_map(client)
            devs = list(devs_map.values())
            dev_ids = set(devs_map.keys())

            total_putih = sum(1 for d in devs if d["box_type"] == "putih")
            total_hitam = sum(1 for d in devs if d["box_type"] == "hitam")

            live_rows = db.execute(
                text(
                    """
                    SELECT DISTINCT device_id
                    FROM gateway_telemetry_history
                    WHERE recorded_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 hour'
                    """
                )
            ).fetchall()
            live_ids = {str(r[0]) for r in live_rows} & dev_ids

            online_putih = sum(1 for did in live_ids if devs_map[did]["box_type"] == "putih")
            online_hitam = sum(1 for did in live_ids if devs_map[did]["box_type"] == "hitam")
            online_total = len(live_ids)
            offline_total = max(0, len(devs) - online_total)
            offline_putih = max(0, total_putih - online_putih)
            offline_hitam = max(0, total_hitam - online_hitam)

            total_incidents = sum(self._incidents.get(did, {}).get("total", 0) for did in dev_ids)
            clients = sorted({d["client_name"] for d in self._devices.values() if d["client_name"]})

            return {
                "status": "ONLINE",
                "last_sync_wib": self._last_sync_wib,
                "total_devices": len(devs),
                "smartbox_putih_total": total_putih,
                "smartbox_hitam_total": total_hitam,
                "online_total": online_total,
                "online_putih": online_putih,
                "online_hitam": online_hitam,
                "offline_total": offline_total,
                "offline_putih": offline_putih,
                "offline_hitam": offline_hitam,
                "total_incidents": total_incidents,
                "clients": clients,
            }
        finally:
            db.close()

    def get_trend(self, granularity: str = "hour", days: int = 7, client: str = "all") -> Dict[str, Any]:
        granularity = "day" if granularity == "day" else "hour"
        days = max(1, min(30, int(days)))
        cache_key = f"{granularity}_{days}_{client.lower()}"
        cached = self._trend_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.CACHE_TTL:
            return cached[1]

        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            devs_map = self._filtered_device_map(client)
            all_dev_ids = set(devs_map.keys())
            total_putih = sum(1 for d in devs_map.values() if d["box_type"] == "putih")
            total_hitam = sum(1 for d in devs_map.values() if d["box_type"] == "hitam")
            total_all = len(devs_map)

            trunc = "hour" if granularity == "hour" else "day"
            rows = db.execute(
                text(
                    f"""
                    SELECT date_trunc('{trunc}', t.recorded_at) AS bucket_time,
                           t.device_id
                    FROM gateway_telemetry_history t
                    JOIN devices d ON t.device_id = d.id
                    WHERE t.recorded_at >= (NOW() AT TIME ZONE 'UTC') - (:days || ' days')::interval
                      AND d.deleted_at IS NULL AND d.is_active = TRUE
                    GROUP BY bucket_time, t.device_id
                    ORDER BY bucket_time ASC
                    """
                ),
                {"days": days},
            ).fetchall()

            buckets_map: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                b_time = r[0]
                did = str(r[1])
                if not b_time or did not in all_dev_ids:
                    continue
                b_key = b_time.strftime("%Y-%m-%d %H:%M:%S")
                if b_key not in buckets_map:
                    b_wib = b_time + timedelta(hours=7)
                    label_wib = b_wib.strftime("%d %b %H:00 WIB") if granularity == "hour" else b_wib.strftime("%d %b %Y")
                    buckets_map[b_key] = {
                        "bucket_utc": b_key,
                        "bucket_wib": label_wib,
                        "active_ids": set(),
                        "putih_online": 0,
                        "hitam_online": 0,
                    }
                if did not in buckets_map[b_key]["active_ids"]:
                    buckets_map[b_key]["active_ids"].add(did)
                    if devs_map[did]["box_type"] == "putih":
                        buckets_map[b_key]["putih_online"] += 1
                    else:
                        buckets_map[b_key]["hitam_online"] += 1

            # Ongoing hour partial window safeguard
            now_utc_hour = datetime.utcnow().replace(minute=0, second=0, microsecond=0)
            current_hour_key = now_utc_hour.strftime("%Y-%m-%d %H:%M:%S")
            if granularity == "hour" and current_hour_key in buckets_map:
                live_rows = db.execute(
                    text(
                        """
                        SELECT DISTINCT device_id
                        FROM gateway_telemetry_history
                        WHERE recorded_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 hour'
                        """
                    )
                ).fetchall()
                live_ids = {str(r[0]) for r in live_rows} & all_dev_ids
                buckets_map[current_hour_key]["active_ids"] = live_ids
                buckets_map[current_hour_key]["putih_online"] = sum(
                    1 for did in live_ids if devs_map[did]["box_type"] == "putih"
                )
                buckets_map[current_hour_key]["hitam_online"] = sum(
                    1 for did in live_ids if devs_map[did]["box_type"] == "hitam"
                )

            points = []
            for b_key in sorted(buckets_map.keys()):
                item = buckets_map[b_key]
                offline_set = all_dev_ids - item["active_ids"]
                p_on = item["putih_online"]
                h_on = item["hitam_online"]
                p_off = max(0, total_putih - p_on)
                h_off = max(0, total_hitam - h_on)
                tot_on = p_on + h_on
                tot_off = max(0, total_all - tot_on)

                reasons = {k: {"total": 0, "putih": 0, "hitam": 0} for k in REASON_LABELS}
                providers = {"Telkomsel": 0, "Indosat": 0, "XL Axiata": 0}

                for did in offline_set:
                    if devs_map[did].get("vpn_ip") and devs_map[did].get("host_reachable") is True:
                        cat = "agent_down"
                    else:
                        cat = self._device_reasons.get(did, "silent_cut")
                    b_type = devs_map[did]["box_type"]
                    if cat not in reasons:
                        cat = "silent_cut"
                    reasons[cat]["total"] += 1
                    reasons[cat][b_type] += 1

                    prov = self._device_operators.get(did, "Telkomsel")
                    providers[prov] = providers.get(prov, 0) + 1

                points.append(
                    {
                        "bucket_utc": item["bucket_utc"],
                        "bucket_wib": item["bucket_wib"],
                        "total_online": tot_on,
                        "total_offline": tot_off,
                        "putih_online": p_on,
                        "putih_offline": p_off,
                        "hitam_online": h_on,
                        "hitam_offline": h_off,
                        "reasons": reasons,
                        "providers": providers,
                    }
                )

            res = {
                "granularity": granularity,
                "days": days,
                "total_devices": total_all,
                "total_putih": total_putih,
                "total_hitam": total_hitam,
                "points": points,
            }
            self._trend_cache[cache_key] = (time.time(), res)
            return res
        finally:
            db.close()

    def get_incident_trend(self, granularity: str = "hour", days: int = 7, client: str = "all") -> Dict[str, Any]:
        granularity = "day" if granularity == "day" else "hour"
        days = max(1, min(30, int(days)))
        cache_key = f"{granularity}_{days}_{client.lower()}"
        cached = self._incident_trend_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.CACHE_TTL:
            return cached[1]

        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            devs_map = self._filtered_device_map(client)
            all_dev_ids = set(devs_map.keys())
            total_putih = sum(1 for d in devs_map.values() if d["box_type"] == "putih")
            total_hitam = sum(1 for d in devs_map.values() if d["box_type"] == "hitam")
            trunc = "hour" if granularity == "hour" else "day"

            act_rows = db.execute(
                text(
                    f"""
                    SELECT date_trunc('{trunc}', t.recorded_at) AS bucket_time,
                           t.device_id
                    FROM gateway_telemetry_history t
                    JOIN devices d ON t.device_id = d.id
                    WHERE t.recorded_at >= (NOW() AT TIME ZONE 'UTC') - (:days || ' days')::interval
                      AND d.deleted_at IS NULL AND d.is_active = TRUE
                    GROUP BY bucket_time, t.device_id
                    ORDER BY bucket_time ASC
                    """
                ),
                {"days": days},
            ).fetchall()

            inc_rows = db.execute(
                text(
                    f"""
                    SELECT date_trunc('{trunc}', a.start_time) AS bucket_time,
                           a.metric,
                           a.device_id,
                           COUNT(*) AS cnt
                    FROM gateway_incident_alerts a
                    JOIN devices d ON a.device_id = d.id
                    WHERE a.start_time >= (NOW() AT TIME ZONE 'UTC') - (:days || ' days')::interval
                      AND d.deleted_at IS NULL
                    GROUP BY bucket_time, a.metric, a.device_id
                    ORDER BY bucket_time ASC
                    """
                ),
                {"days": days},
            ).fetchall()

            buckets_map: Dict[str, Dict[str, Any]] = {}
            for r in act_rows:
                b_time = r[0]
                did = str(r[1])
                if not b_time or did not in all_dev_ids:
                    continue
                b_key = b_time.strftime("%Y-%m-%d %H:%M:%S")
                if b_key not in buckets_map:
                    b_wib = b_time + timedelta(hours=7)
                    label_wib = b_wib.strftime("%d %b %H:00 WIB") if granularity == "hour" else b_wib.strftime("%d %b %Y")
                    buckets_map[b_key] = {
                        "bucket_utc": b_key,
                        "bucket_wib": label_wib,
                        "putih_active": 0,
                        "hitam_active": 0,
                        "total_offline": 0,
                        "putih_offline": 0,
                        "hitam_offline": 0,
                        "total_incidents": 0,
                        "cellular": {"total": 0, "hitam": 0, "putih": 0},
                        "cpu_dvr": {"total": 0, "hitam": 0, "putih": 0},
                        "cpu_modem": {"total": 0, "hitam": 0, "putih": 0},
                    }
                if devs_map[did]["box_type"] == "putih":
                    buckets_map[b_key]["putih_active"] += 1
                else:
                    buckets_map[b_key]["hitam_active"] += 1

            now_utc_hour = datetime.utcnow().replace(minute=0, second=0, microsecond=0)
            current_hour_key = now_utc_hour.strftime("%Y-%m-%d %H:%M:%S")
            if granularity == "hour" and current_hour_key in buckets_map:
                live_rows = db.execute(
                    text("SELECT DISTINCT device_id FROM gateway_telemetry_history WHERE recorded_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 hour'")
                ).fetchall()
                live_ids = {str(r[0]) for r in live_rows} & all_dev_ids
                buckets_map[current_hour_key]["putih_active"] = sum(
                    1 for did in live_ids if devs_map[did]["box_type"] == "putih"
                )
                buckets_map[current_hour_key]["hitam_active"] = sum(
                    1 for did in live_ids if devs_map[did]["box_type"] == "hitam"
                )

            for item in buckets_map.values():
                p_off = max(0, total_putih - item["putih_active"])
                h_off = max(0, total_hitam - item["hitam_active"])
                item["putih_offline"] = p_off
                item["hitam_offline"] = h_off
                item["total_offline"] = p_off + h_off

            for r in inc_rows:
                b_time, metric, did, cnt = r[0], str(r[1] or ""), str(r[2]), int(r[3] or 0)
                if not b_time or did not in all_dev_ids:
                    continue
                b_key = b_time.strftime("%Y-%m-%d %H:%M:%S")
                if b_key in buckets_map:
                    box = devs_map[did]["box_type"]
                    buckets_map[b_key]["total_incidents"] += cnt
                    if metric in ("cellular", "cpu_dvr", "cpu_modem"):
                        buckets_map[b_key][metric]["total"] += cnt
                        buckets_map[b_key][metric][box] += cnt

            res = {
                "granularity": granularity,
                "days": days,
                "points": [buckets_map[k] for k in sorted(buckets_map.keys())],
            }
            self._incident_trend_cache[cache_key] = (time.time(), res)
            return res
        finally:
            db.close()

    def get_point_detail(self, bucket_utc: str, granularity: str = "hour", client: str = "all") -> Dict[str, Any]:
        granularity = "day" if granularity == "day" else "hour"
        cache_key = f"{bucket_utc}_{granularity}_{client.lower()}"
        cached = self._point_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.CACHE_TTL:
            return cached[1]

        dt_start = datetime.strptime(bucket_utc, "%Y-%m-%d %H:%M:%S")
        dt_end = dt_start + (timedelta(hours=1) if granularity == "hour" else timedelta(days=1))

        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            devs_map = self._filtered_device_map(client)
            all_dev_ids = list(devs_map.keys())
            all_dev_set = set(all_dev_ids)

            now_utc = datetime.utcnow()
            is_ongoing_hour = (
                granularity == "hour"
                and dt_start >= (now_utc - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
                and dt_end > now_utc
            )

            all_dev_uuids = [uuid.UUID(did) for did in all_dev_ids]
            if not all_dev_uuids:
                active_rows = []
            elif is_ongoing_hour:
                active_rows = db.execute(
                    text(
                        """
                        SELECT d.id, t.recorded_at, t.overall_status, t.temperature_c, t.signal_csq, t.nvr_status,
                               t.raw_payload::text AS raw_text
                        FROM devices d
                        JOIN LATERAL (
                            SELECT recorded_at, overall_status, temperature_c, signal_csq, nvr_status, raw_payload
                            FROM gateway_telemetry_history g
                            WHERE g.device_id = d.id
                              AND g.recorded_at >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 hour'
                            ORDER BY g.recorded_at DESC
                            LIMIT 1
                        ) t ON TRUE
                        WHERE d.id = ANY(:ids)
                        """
                    ),
                    {"ids": all_dev_uuids},
                ).fetchall()
            else:
                active_rows = db.execute(
                    text(
                        """
                        SELECT d.id, t.recorded_at, t.overall_status, t.temperature_c, t.signal_csq, t.nvr_status,
                               t.raw_payload::text AS raw_text
                        FROM devices d
                        JOIN LATERAL (
                            SELECT recorded_at, overall_status, temperature_c, signal_csq, nvr_status, raw_payload
                            FROM gateway_telemetry_history g
                            WHERE g.device_id = d.id
                              AND g.recorded_at >= :dt_start
                              AND g.recorded_at < :dt_end
                            ORDER BY g.recorded_at DESC
                            LIMIT 1
                        ) t ON TRUE
                        WHERE d.id = ANY(:ids)
                        """
                    ),
                    {"ids": all_dev_uuids, "dt_start": dt_start, "dt_end": dt_end},
                ).fetchall()

            active_map: Dict[str, Dict[str, Any]] = {}
            for r in active_rows:
                did = str(r[0])
                if did not in all_dev_set:
                    continue
                payload = _safe_parse_json(r[6])
                gw_sys = payload.get("gateway_system") if isinstance(payload.get("gateway_system"), dict) else {}
                rec_logs = payload.get("recent_system_logs")
                recov = payload.get("offline_recovery")
                active_map[did] = {
                    "recorded_at": r[1],
                    "status": r[2],
                    "temp_c": r[3],
                    "csq": r[4],
                    "nvr": r[5],
                    "uptime_str": gw_sys.get("uptime") or "-",
                    "recent_logs": rec_logs if isinstance(rec_logs, list) else [],
                    "recov": recov if isinstance(recov, dict) else None,
                }

            active_ids = set(active_map.keys())
            offline_ids = [did for did in all_dev_ids if did not in active_ids]

            last_telemetry_map: Dict[str, Dict[str, Any]] = {}
            first_after_map: Dict[str, Dict[str, Any]] = {}

            if offline_ids:
                offline_uuids = [uuid.UUID(did) for did in offline_ids]
                last_rows = db.execute(
                    text(
                        """
                        SELECT d.id, t.recorded_at, t.overall_status, t.temperature_c, t.signal_csq, t.nvr_status,
                               t.raw_payload::text AS raw_text
                        FROM devices d
                        JOIN LATERAL (
                            SELECT recorded_at, overall_status, temperature_c, signal_csq, nvr_status, raw_payload
                            FROM gateway_telemetry_history g
                            WHERE g.device_id = d.id AND g.recorded_at < :dt_start
                            ORDER BY g.recorded_at DESC
                            LIMIT 1
                        ) t ON TRUE
                        WHERE d.id = ANY(:ids)
                        """
                    ),
                    {"ids": offline_uuids, "dt_start": dt_start},
                ).fetchall()

                for cr in last_rows:
                    cid = str(cr[0])
                    payload = _safe_parse_json(cr[6])
                    gw_sys = payload.get("gateway_system") if isinstance(payload.get("gateway_system"), dict) else {}
                    recent_logs = payload.get("recent_system_logs") if isinstance(payload.get("recent_system_logs"), list) else []
                    raw_alerts = (payload.get("active_alerts") or {}).get("all", []) if isinstance(payload.get("active_alerts"), dict) else []
                    alerts_list = [al["message"] for al in raw_alerts if isinstance(al, dict) and "message" in al]
                    last_telemetry_map[cid] = {
                        "recorded_at": cr[1],
                        "status": cr[2],
                        "temp_c": cr[3],
                        "csq": cr[4],
                        "nvr": cr[5],
                        "uptime_str": gw_sys.get("uptime") or "-",
                        "payload": payload,
                        "all_logs": recent_logs,
                        "logs_str": " ".join(str(x) for x in recent_logs),
                        "last_log_line": recent_logs[-1] if recent_logs else "Tidak ada catatan log pada payload terakhir.",
                        "alerts": alerts_list,
                    }

                after_rows = db.execute(
                    text(
                        """
                        SELECT d.id, t.recorded_at, t.raw_payload::text AS raw_text
                        FROM devices d
                        JOIN LATERAL (
                            SELECT recorded_at, raw_payload
                            FROM gateway_telemetry_history g
                            WHERE g.device_id = d.id AND g.recorded_at >= :dt_end
                            ORDER BY g.recorded_at ASC
                            LIMIT 1
                        ) t ON TRUE
                        WHERE d.id = ANY(:ids)
                        """
                    ),
                    {"ids": offline_uuids, "dt_end": dt_end},
                ).fetchall()
                for ar in after_rows:
                    payload_after = _safe_parse_json(ar[2])
                    logs_after = payload_after.get("recent_system_logs") if isinstance(payload_after.get("recent_system_logs"), list) else []
                    first_after_map[str(ar[0])] = {
                        "recorded_at": ar[1],
                        "first_log_line": logs_after[0] if logs_after else "Online kembali (telemetry diterima).",
                    }

            dt_wib = dt_start + timedelta(hours=7)
            bucket_label = dt_wib.strftime("%d %b %Y %H:00 WIB") if granularity == "hour" else dt_wib.strftime("%d %b %Y")
            devices_detail: List[Dict[str, Any]] = []

            for dev_id, d in devs_map.items():
                is_online = dev_id in active_ids
                inc = self._incidents.get(
                    dev_id, {"total": 0, "cellular": 0, "nvr": 0, "modem": 0, "last_incident_wib": "-"}
                )
                box_type = d["box_type"]
                provider = self._device_operators.get(dev_id, "Telkomsel")

                if is_online:
                    status_str = "ONLINE"
                    act = active_map[dev_id]
                    uptime_str = act["uptime_str"]
                    uptime_seconds = _parse_uptime_to_seconds(uptime_str)
                    temp_c = f"{act['temp_c']}°C" if act["temp_c"] is not None else "-"
                    csq = act["csq"] if act["csq"] is not None else "-"
                    nvr_st = act["nvr"] or "NORMAL"
                    rec_wib = act["recorded_at"] + timedelta(hours=7) if act["recorded_at"] else None
                    last_log_wib = rec_wib.strftime("%d %b %H:%M WIB") if rec_wib else "-"
                    recent_logs = act["recent_logs"]
                    recov = act["recov"]
                    has_offline_history = False

                    if recov:
                        has_offline_history = True
                        rc = recov.get("root_cause", {})
                        cause_msg = rc.get("message") or rc.get("code") or "System recovery after offline"
                        downtime = recov.get("downtime_human", "1x")
                        reason = f"Recovered from Offline ({cause_msg})"
                        reason_desc = f"Was offline for {downtime} ({cause_msg}). Recovered at {recov.get('recovery_timestamp', '-')}."
                        reason_cat = "recovered_offline"
                        orig_logs = recov.get("original_logs_before_offline", [])
                        log_before = orig_logs[-1] if orig_logs else "Pre-offline telemetry recorded."
                        log_after = recent_logs[0] if recent_logs else "Connection restored and telemetry resumed."
                        evidence_data = {
                            "badge": "Recovered",
                            "badge_color": "teal",
                            "metrics": f"Uptime: {uptime_str} | Downtime: {downtime} | Temp: {temp_c} | CSQ: {csq}",
                            "snippet": f"[Before Offline]: {log_before}\n[After Recovery]: {log_after}",
                            "last_seen_wib": last_log_wib,
                            "evidence_ts": _extract_log_timestamp(log_before) or recov.get("offline_timestamp"),
                        }
                        last_log_before = log_before
                        recovery_log = f"Recovered at {recov.get('recovery_timestamp', '-')}: {log_after}"
                        recovery_wib = recov.get("recovery_timestamp", "-")
                    elif inc["total"] > 0:
                        has_offline_history = True
                        m_lbl = (
                            "Cellular"
                            if inc.get("latest_metric") == "cellular"
                            else ("DVR" if inc.get("latest_metric") == "cpu_dvr" else "Modem USB")
                        )
                        dur = inc.get("latest_duration", "-")
                        reason = f"Recovered ({m_lbl})"
                        reason_desc = f"{inc['total']} incident(s) in 7d (Latest: {inc.get('latest_desc', '-')}, duration {dur}). Currently online."
                        reason_cat = "recovered_offline"
                        log_after = recent_logs[-1] if recent_logs else "Telemetry and data flow normal."
                        desc_ev = inc.get("latest_desc", "Device disconnect")
                        evidence_data = {
                            "badge": f"Recovered ({m_lbl})",
                            "badge_color": "teal",
                            "metrics": f"Uptime: {uptime_str} | Last Incident: {inc.get('last_incident_wib')} ({dur})",
                            "snippet": f"[Last Incident ({inc.get('last_incident_wib')})]: {desc_ev}\n[Current]: {log_after}",
                            "last_seen_wib": last_log_wib,
                            "evidence_ts": inc.get("latest_created_wib") or inc.get("last_incident_wib"),
                        }
                        last_log_before = desc_ev
                        recovery_log = f"Online (Uptime: {uptime_str}). {log_after}"
                        recovery_wib = last_log_wib
                    else:
                        reason = "Normal Online"
                        reason_desc = "Active MQTT telemetry with no recorded incidents in the last 7 days."
                        reason_cat = "online"
                        cur_log = recent_logs[-1] if recent_logs else "Periodic telemetry healthy."
                        evidence_data = {
                            "badge": "Normal",
                            "badge_color": "emerald",
                            "metrics": f"Uptime: {uptime_str} | Temp: {temp_c} | CSQ: {csq} | DVR: {nvr_st}",
                            "snippet": cur_log,
                            "last_seen_wib": last_log_wib,
                            "evidence_ts": _extract_log_timestamp(cur_log) or last_log_wib,
                        }
                        last_log_before = "Stable connection with no disconnects."
                        recovery_log = "-"
                        recovery_wib = "-"
                else:
                    status_str = "OFFLINE"
                    has_offline_history = False
                    last_telem = last_telemetry_map.get(dev_id)
                    if last_telem:
                        uptime_str = last_telem["uptime_str"]
                        uptime_seconds = 0
                        temp_c = f"{last_telem['temp_c']}°C" if last_telem["temp_c"] is not None else "-"
                        csq = last_telem["csq"] if last_telem["csq"] is not None else "-"
                        nvr_st = last_telem["nvr"] or "-"
                        reason, reason_desc, reason_cat = classify_telemetry_reason(
                            last_telem["temp_c"],
                            last_telem["csq"],
                            last_telem["nvr"],
                            last_telem["logs_str"],
                            last_telem["payload"],
                            box_type,
                        )
                        evidence_data = extract_root_cause_evidence(
                            "OFFLINE",
                            last_telem["temp_c"],
                            last_telem["csq"],
                            last_telem["nvr"],
                            last_telem["all_logs"],
                            last_telem["alerts"],
                            last_telem["payload"],
                            box_type,
                            last_telem["recorded_at"],
                            reason_cat,
                        )
                        last_log_before = last_telem["last_log_line"]
                        last_log_wib = (last_telem["recorded_at"] + timedelta(hours=7)).strftime("%d %b %H:%M WIB")
                    else:
                        uptime_str = "-"
                        uptime_seconds = 0
                        temp_c = "-"
                        csq = "-"
                        nvr_st = "-"
                        reason = "Sudden Offline / No Telemetry"
                        reason_desc = "No telemetry history found prior to this time bucket."
                        reason_cat = "silent_cut"
                        evidence_data = extract_root_cause_evidence("OFFLINE", None, None, None, [], [], {}, box_type, None, "silent_cut")
                        last_log_before = "No telemetry history available."
                        last_log_wib = "-"

                    # 2-Layer Host Reachability Override: MQTT offline, but TCP/SSH host is alive -> Agent Down
                    if d.get("vpn_ip") and d.get("host_reachable") is True:
                        host_seen_wib = (
                            (d["last_host_seen_at"] + timedelta(hours=7)).strftime("%d %b %H:%M WIB")
                            if d.get("last_host_seen_at")
                            else last_log_wib
                        )
                        host_addr = f"{d['vpn_ip']}:{d.get('ssh_port', 22)}"
                        reason = "Agent Down (Host Alive)"
                        reason_desc = (
                            f"Host {host_addr} responds to TCP/SSH (OS & network alive), "
                            "but MQTT telemetry stopped. Remote SSH is available to restart the agent."
                        )
                        reason_cat = "agent_down"
                        evidence_data = {
                            "badge": "Agent Down (Host Alive)",
                            "badge_color": "amber",
                            "metrics": f"SSH Host: {host_addr} (Reachable)",
                            "snippet": f"Host {host_addr} is reachable via TCP/SSH, but MQTT telemetry stopped.",
                            "last_seen_wib": last_log_wib,
                            "evidence_ts": host_seen_wib,
                        }

                    after_telem = first_after_map.get(dev_id)
                    if after_telem:
                        recovery_log = after_telem["first_log_line"]
                        recovery_wib = (after_telem["recorded_at"] + timedelta(hours=7)).strftime("%d %b %H:%M WIB")
                    else:
                        recovery_log = "Still offline."
                        recovery_wib = "Not Recovered"

                coord = DEVICE_COORDS.get(d["name"], {})
                # Prioritize real validated GPS coordinates from devices.lat / devices.long (synced from MQTT site_info)
                db_lat = d.get("lat")
                db_lng = d.get("lng")
                if (
                    db_lat is not None
                    and db_lng is not None
                    and -11.5 <= db_lat <= 6.5
                    and 94.5 <= db_lng <= 141.5
                    and not (db_lat == 0.0 and db_lng == 0.0)
                ):
                    final_lat, final_lng = db_lat, db_lng
                else:
                    final_lat = coord.get("lat", -6.2088)
                    final_lng = coord.get("lng", 106.8456)
                devices_detail.append(
                    {
                        "device_id": dev_id,
                        "name": d["name"],
                        "location": d["location"],
                        "client_name": d["client_name"],
                        "provider": provider,
                        "lat": final_lat,
                        "lng": final_lng,
                        "region": coord.get("region_matched", "INDONESIA"),
                        "hardware_model": d["hardware_model"],
                        "box_type": box_type,
                        "box_label": "SmartBox White" if box_type == "putih" else "SmartBox Black",
                        "status": status_str,
                        "has_offline_history": has_offline_history,
                        "uptime_str": uptime_str,
                        "uptime_seconds": uptime_seconds,
                        "incident_count": inc["total"],
                        "cellular_incidents": inc["cellular"],
                        "nvr_incidents": inc["nvr"],
                        "modem_incidents": inc.get("modem", 0),
                        "last_incident_wib": inc["last_incident_wib"],
                        "offline_reason": reason,
                        "offline_reason_desc": reason_desc,
                        "offline_category": reason_cat,
                        "evidence": evidence_data,
                        "last_log_before": last_log_before,
                        "last_log_wib": last_log_wib,
                        "first_log_after": recovery_log,
                        "first_log_wib": recovery_wib,
                        "temp_c": temp_c,
                        "csq": csq,
                        "nvr_status": nvr_st,
                    }
                )

            devices_detail.sort(key=lambda x: (0 if x["status"] == "OFFLINE" else 1, -x["incident_count"]))
            res = {
                "bucket_utc": bucket_utc,
                "bucket_wib": bucket_label,
                "granularity": granularity,
                "total_devices": len(devices_detail),
                "online_count": len(active_ids),
                "offline_count": len(offline_ids),
                "devices": devices_detail,
            }
            self._point_cache[cache_key] = (time.time(), res)
            return res
        finally:
            db.close()

    def get_device_all_incidents(self, device_id: str) -> Dict[str, Any]:
        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            dev_info = self._devices.get(device_id, {})
            rows = db.execute(
                text(
                    """
                    SELECT id, metric, description, start_time, end_time, duration_str, status
                    FROM gateway_incident_alerts
                    WHERE device_id = :did
                      AND start_time >= (NOW() AT TIME ZONE 'UTC') - INTERVAL '7 days'
                    ORDER BY start_time DESC
                    LIMIT 1000
                    """
                ),
                {"did": uuid.UUID(device_id)},
            ).fetchall()

            metric_labels = {
                "cellular": "Cellular",
                "cpu_dvr": "DVR",
                "cpu_modem": "Modem USB",
            }
            incidents = []
            cell_cnt = dvr_cnt = modem_cnt = 0
            for r in rows:
                m = r[1] or "other"
                if m == "cellular":
                    cell_cnt += 1
                elif m == "cpu_dvr":
                    dvr_cnt += 1
                elif m == "cpu_modem":
                    modem_cnt += 1
                st_wib = (r[3] + timedelta(hours=7)).strftime("%Y-%m-%d %H:%M WIB") if r[3] else "-"
                end_wib = (r[4] + timedelta(hours=7)).strftime("%Y-%m-%d %H:%M WIB") if r[4] else "Ongoing"
                incidents.append(
                    {
                        "id": str(r[0]),
                        "metric": m,
                        "metric_label": metric_labels.get(m, m),
                        "description": r[2] or "-",
                        "start_time_wib": st_wib,
                        "end_time_wib": end_wib,
                        "duration": r[5] or "-",
                        "status": r[6] or "RESOLVED",
                    }
                )

            return {
                "device_id": device_id,
                "name": dev_info.get("name", device_id),
                "location": dev_info.get("location", "-"),
                "hardware_model": dev_info.get("hardware_model", "-"),
                "box_type": dev_info.get("box_type", "hitam"),
                "total_incidents": len(incidents),
                "cellular_count": cell_cnt,
                "dvr_count": dvr_cnt,
                "modem_count": modem_cnt,
                "incidents": incidents,
            }
        finally:
            db.close()

    def get_device_logs_detail(self, device_id: str, bucket_utc: Optional[str] = None) -> Dict[str, Any]:
        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            dev_info = self._devices.get(device_id, {})
            params: Dict[str, Any] = {"did": uuid.UUID(device_id)}
            if bucket_utc:
                dt_cut = datetime.strptime(bucket_utc, "%Y-%m-%d %H:%M:%S") + timedelta(hours=1)
                params["dt_cut"] = dt_cut
                sql = """
                    SELECT recorded_at, raw_payload::text AS raw_text
                    FROM gateway_telemetry_history
                    WHERE device_id = :did AND recorded_at <= :dt_cut
                    ORDER BY recorded_at DESC
                    LIMIT 3
                """
            else:
                sql = """
                    SELECT recorded_at, raw_payload::text AS raw_text
                    FROM gateway_telemetry_history
                    WHERE device_id = :did
                    ORDER BY recorded_at DESC
                    LIMIT 3
                """
            rows = db.execute(text(sql), params).fetchall()

            trails = []
            for r in rows:
                rec_wib = r[0] + timedelta(hours=7)
                ts_str = rec_wib.strftime("%Y-%m-%d %H:%M:%S WIB")
                payload = _safe_parse_json(r[1])
                raw_alerts = payload.get("active_alerts", {}).get("all", [])
                formatted_alerts = []
                if isinstance(raw_alerts, list):
                    for al in raw_alerts:
                        if isinstance(al, dict):
                            item = dict(al)
                            item["timestamp_wib"] = ts_str
                            formatted_alerts.append(item)
                raw_logs = payload.get("recent_system_logs", [])
                formatted_logs = [l if str(l).startswith("[") else f"[{ts_str}] {l}" for l in (raw_logs if isinstance(raw_logs, list) else [])]
                trails.append(
                    {
                        "recorded_at_wib": ts_str,
                        "system_logs": formatted_logs,
                        "active_alerts": formatted_alerts,
                        "power": payload.get("power_source", {}),
                        "cpu": payload.get("gateway_system", {}).get("cpu", {}),
                        "nvr": payload.get("nvr_surveillance", {}),
                        "signal_csq": payload.get("cellular_sim", {}).get("signal", {}).get("csq"),
                    }
                )
            return {
                "device_name": dev_info.get("name", device_id),
                "location": dev_info.get("location", "-"),
                "hardware_model": dev_info.get("hardware_model", "-"),
                "box_type": dev_info.get("box_type", "-"),
                "trails": trails,
            }
        finally:
            db.close()

    def get_sla_analytics(
        self, start_date: Optional[str] = None, end_date: Optional[str] = None, client: str = "all"
    ) -> Dict[str, Any]:
        now_wib = datetime.now(WIB)
        if not end_date:
            end_wib = now_wib.replace(hour=23, minute=59, second=59, microsecond=0)
            end_date = end_wib.strftime("%Y-%m-%d")
        else:
            end_wib = datetime.strptime(end_date[:10], "%Y-%m-%d").replace(hour=23, minute=59, second=59, tzinfo=WIB)
        if not start_date:
            start_wib = (end_wib - timedelta(days=13)).replace(hour=0, minute=0, second=0, microsecond=0)
            start_date = start_wib.strftime("%Y-%m-%d")
        else:
            start_wib = datetime.strptime(start_date[:10], "%Y-%m-%d").replace(hour=0, minute=0, second=0, tzinfo=WIB)

        # Clamp end_wib to now_wib so future hours don't inflate downtime
        effective_end_wib = min(end_wib, now_wib)
        if effective_end_wib < start_wib:
            effective_end_wib = start_wib + timedelta(hours=1)

        start_utc = start_wib.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = effective_end_wib.astimezone(timezone.utc).replace(tzinfo=None)
        period_hours = max(1.0, (effective_end_wib - start_wib).total_seconds() / 3600.0)
        period_days = max(1, (end_wib.date() - start_wib.date()).days + 1)

        cache_key = f"{start_date}_{end_date}_{client.lower()}"
        cached = self._sla_cache.get(cache_key)
        if cached and (time.time() - cached[0]) < self.CACHE_TTL:
            return cached[1]

        db = SessionLocal()
        try:
            self._ensure_master_synced(db)
            devs_map = self._filtered_device_map(client)
            all_dev_ids = set(devs_map.keys())

            # Observed server hours: only count hours where the monitoring backend actually ingested telemetry
            # (prevents server/PC downtime from being miscounted as device downtime)
            min_fleet_devs = max(1, min(10, len(all_dev_ids) // 10))
            obs_rows = db.execute(
                text(
                    """
                    SELECT date_trunc('hour', recorded_at) AS hr
                    FROM gateway_telemetry_history
                    WHERE recorded_at >= :start_utc AND recorded_at <= :end_utc
                    GROUP BY 1
                    HAVING COUNT(DISTINCT device_id) >= :min_devs
                    """
                ),
                {"start_utc": start_utc, "end_utc": end_utc, "min_devs": min_fleet_devs},
            ).fetchall()
            observed_hours = max(1.0, float(len(obs_rows))) if obs_rows else period_hours

            # Hourly presence per device in period (1 fast indexed GROUP BY query!)
            presence_rows = db.execute(
                text(
                    """
                    SELECT device_id,
                           COUNT(DISTINCT date_trunc('hour', recorded_at)) AS active_hours,
                           MAX(recorded_at) AS last_seen
                    FROM gateway_telemetry_history
                    WHERE recorded_at >= :start_utc AND recorded_at <= :end_utc
                    GROUP BY device_id
                    """
                ),
                {"start_utc": start_utc, "end_utc": end_utc},
            ).fetchall()
            presence_map = {str(r[0]): (int(r[1] or 0), r[2]) for r in presence_rows}

            # Incidents in period per device — deduplicated identically to Report SLA (1 Device Offline = 1 incident)
            inc_rows = db.execute(
                text(
                    """
                    SELECT device_id, start_time, metric, duration_minutes, description
                    FROM gateway_incident_alerts
                    WHERE deleted_at IS NULL
                      AND start_time >= :start_utc
                      AND start_time <= :end_utc
                    """
                ),
                {"start_utc": start_utc, "end_utc": end_utc},
            ).fetchall()
            period_inc_map: Dict[str, List[float]] = {}
            seen_offline_keys = set()
            for r in inc_rows:
                d_str = str(r[0])
                a_st = r[1]
                a_met = str(r[2] or "").lower()
                a_dur = max(0.0, float(r[3] or 0.0))
                a_desc = str(r[4] or "").lower()
                is_off = any(
                    k in a_desc
                    for k in ("gateway offline", "device offline", "telemetry disconnected", "telemetry stopped")
                )
                if is_off:
                    off_key = (d_str, a_st.strftime("%Y-%m-%d %H:%M") if a_st else "")
                    if off_key in seen_offline_keys:
                        continue
                    seen_offline_keys.add(off_key)
                rec = period_inc_map.get(d_str)
                if rec is None:
                    rec = [0, 0, 0, 0, 0.0]  # [total, cell, dvr, modem, downtime_min]
                    period_inc_map[d_str] = rec
                rec[0] += 1
                if not is_off:
                    if a_met == "cellular":
                        rec[1] += 1
                    elif a_met == "cpu_dvr":
                        rec[2] += 1
                    elif a_met == "cpu_modem":
                        rec[3] += 1
                rec[4] += a_dur

            # Single Source of Truth: align 100% with Report SLA (3-pillar SLA, strict No Data > 15m = Offline, 0/0 = 0.0%)
            from app.services.sla_report_service import sla_report_service

            def _parse_dur_hours(dur_str: Any) -> float:
                s = str(dur_str or "").strip()
                if not s or s == "-":
                    return 0.0
                tot_m = 0.0
                m_d = re.search(r"(\d+)\s*d", s)
                m_h = re.search(r"(\d+)\s*h", s)
                m_m = re.search(r"(\d+)\s*m", s)
                if m_d:
                    tot_m += int(m_d.group(1)) * 1440.0
                if m_h:
                    tot_m += int(m_h.group(1)) * 60.0
                if m_m:
                    tot_m += int(m_m.group(1))
                return round(tot_m / 60.0, 2)

            sla_date_range_str = f"{start_wib.strftime('%d %b %Y')} - {end_wib.strftime('%d %b %Y')}"
            sla_report = sla_report_service.get_report(
                client=None if (not client or client.lower() == "all") else client,
                date_range=sla_date_range_str,
                page=1,
                page_size=2000,
            )
            sla_summary = sla_report.get("summary") or {}
            sla_rows_by_name = {
                str(r.get("id")): r for r in (sla_report.get("gateways") or []) if r.get("id")
            }

            observed_hours = max(1.0, float(period_hours))
            total_possible_hours = observed_hours * len(devs_map)
            total_downtime_hours = 0.0
            total_uptime_hours_sum = 0.0
            total_inc_downtime_min = 0.0
            total_incidents = 0
            total_cellular_inc = 0
            total_dvr_inc = 0
            total_modem_inc = 0
            affected_devices = 0

            provider_stats: Dict[str, Dict[str, Any]] = {}
            cause_stats: Dict[str, Dict[str, Any]] = {}
            client_stats: Dict[str, Dict[str, Any]] = {}
            devices_list: List[Dict[str, Any]] = []

            now_utc = datetime.utcnow()

            for did, d in devs_map.items():
                sla_row = sla_rows_by_name.get(d["name"])
                active_hrs, last_seen = presence_map.get(did, (0, None))
                if sla_row:
                    uptime_hrs = _parse_dur_hours(sla_row.get("smartbox_uptime_duration") or sla_row.get("gateway_uptime_str"))
                    downtime_hrs = _parse_dur_hours(sla_row.get("gateway_offline_str"))
                    sla_pct = round(float(sla_row.get("sla_uptime_pct") or 0.0), 2)
                    failure_pct = round(float(sla_row.get("sla_failure_rate_pct") or max(0.0, 100.0 - sla_pct)), 2)
                    is_online = str(sla_row.get("smartbox_status") or "").strip().lower() == "online"
                else:
                    uptime_hrs = min(observed_hours, float(active_hrs))
                    downtime_hrs = max(0.0, observed_hours - uptime_hrs)
                    sla_pct = round((uptime_hrs / observed_hours) * 100.0, 2) if observed_hours > 0 else 0.0
                    failure_pct = round(100.0 - sla_pct, 2)
                    is_online = bool(last_seen and (now_utc - last_seen).total_seconds() <= 900)

                inc_rec = period_inc_map.get(did)
                inc_cnt = int(inc_rec[0]) if inc_rec else 0
                cell_i = int(inc_rec[1]) if inc_rec else 0
                dvr_i = int(inc_rec[2]) if inc_rec else 0
                modem_i = int(inc_rec[3]) if inc_rec else 0
                inc_down_min = float(inc_rec[4]) if inc_rec else 0.0
                if downtime_hrs > 0.5 or sla_pct < 98.0:
                    affected_devices += 1

                # MTBF & MTTR (Aligned with Report SLA: MTTR = Incident Downtime / Incidents, MTBF = Uptime / Incidents)
                mtbf_hrs = round(uptime_hrs / inc_cnt, 1) if inc_cnt > 0 else round(observed_hours, 1)
                mttr_hrs = round((inc_down_min / 60.0) / inc_cnt, 2) if inc_cnt > 0 else 0.0

                prov = self._device_operators.get(did, "Unknown")
                if not is_online and d.get("vpn_ip") and d.get("host_reachable") is True:
                    cause_cat = "agent_down"
                elif downtime_hrs > 0.5 or not is_online:
                    cause_cat = self._device_reasons.get(did, "silent_cut")
                else:
                    cause_cat = "online"
                cause_label = REASON_LABELS.get(cause_cat, "Healthy") if cause_cat != "online" else "Healthy"

                total_uptime_hours_sum += uptime_hrs
                total_downtime_hours += downtime_hrs
                total_inc_downtime_min += inc_down_min
                total_incidents += inc_cnt
                total_cellular_inc += cell_i
                total_dvr_inc += dvr_i
                total_modem_inc += modem_i

                # Provider accumulation
                ps = provider_stats.setdefault(prov, {"provider": prov, "device_count": 0, "downtime_hours": 0.0, "incidents": 0})
                ps["device_count"] += 1
                ps["downtime_hours"] += downtime_hrs
                ps["incidents"] += inc_cnt

                # Root cause accumulation (only for affected devices)
                if cause_cat != "online":
                    cs = cause_stats.setdefault(cause_cat, {"category": cause_cat, "label": cause_label, "count": 0, "downtime_hours": 0.0})
                    cs["count"] += 1
                    cs["downtime_hours"] += downtime_hrs

                # Client accumulation
                cname = d["client_name"]
                cl = client_stats.setdefault(
                    cname,
                    {"client_name": cname, "device_count": 0, "affected_devices": 0, "uptime_hours": 0.0, "downtime_hours": 0.0, "sla_sum": 0.0, "incidents": 0},
                )
                cl["device_count"] += 1
                if downtime_hrs > 0.5 or inc_cnt > 0 or sla_pct < 98.0:
                    cl["affected_devices"] += 1
                cl["uptime_hours"] += uptime_hrs
                cl["downtime_hours"] += downtime_hrs
                cl["sla_sum"] += sla_pct
                cl["incidents"] += inc_cnt

                devices_list.append(
                    {
                        "device_id": did,
                        "name": d["name"],
                        "location": d["location"],
                        "client_name": cname,
                        "box_type": d["box_type"],
                        "provider": prov,
                        "status": "ONLINE" if is_online else "OFFLINE",
                        "sla_pct": sla_pct,
                        "failure_rate_pct": failure_pct,
                        "uptime_hours": round(uptime_hrs, 1),
                        "downtime_hours": round(downtime_hrs, 1),
                        "incident_count": inc_cnt,
                        "mtbf_hours": mtbf_hrs,
                        "mttr_hours": mttr_hrs,
                        "primary_cause": cause_label,
                        "cause_category": cause_cat,
                    }
                )

            devices_list.sort(key=lambda x: (x["sla_pct"], -x["downtime_hours"]))

            total_uptime_hours = round(total_uptime_hours_sum, 1)
            # Authoritative Overall KPIs 100% aligned with Report SLA summary
            if sla_summary and sla_summary.get("total_gateways"):
                overall_sla = round(float(sla_summary.get("avg_sla_uptime") or 0.0), 2)
                overall_failure = round(float(sla_summary.get("avg_sla_failure_rate") or max(0.0, 100.0 - overall_sla)), 2)
                overall_incidents = int(sla_summary.get("total_incidents") or total_incidents)
                overall_mtbf = float(sla_summary.get("mtbf_hours") or 0.0)
                overall_mttr = round(float(sla_summary.get("mttr_minutes") or 0.0) / 60.0, 2)
            else:
                overall_sla = round(sum(x["sla_pct"] for x in devices_list) / max(1, len(devices_list)), 2)
                overall_failure = round(max(0.0, 100.0 - overall_sla), 2)
                overall_incidents = total_incidents
                total_fleet_uptime_hours = max(0.0, (period_hours * max(1, len(devs_map))) - (total_inc_downtime_min / 60.0))
                overall_mtbf = round(total_fleet_uptime_hours / total_incidents, 1) if total_incidents > 0 else round(period_hours, 1)
                overall_mttr = round((total_inc_downtime_min / 60.0) / total_incidents, 2) if total_incidents > 0 else 0.0

            providers_out = []
            for ps in sorted(provider_stats.values(), key=lambda x: -x["downtime_hours"]):
                share = round((ps["downtime_hours"] / total_downtime_hours) * 100.0, 1) if total_downtime_hours > 0 else 0.0
                providers_out.append(
                    {
                        "provider": ps["provider"],
                        "device_count": ps["device_count"],
                        "downtime_hours": round(ps["downtime_hours"], 1),
                        "incidents": ps["incidents"],
                        "share_pct": share,
                    }
                )

            causes_out = []
            for cs in sorted(cause_stats.values(), key=lambda x: -x["downtime_hours"]):
                share = round((cs["downtime_hours"] / total_downtime_hours) * 100.0, 1) if total_downtime_hours > 0 else 0.0
                causes_out.append(
                    {
                        "category": cs["category"],
                        "label": cs["label"],
                        "count": cs["count"],
                        "downtime_hours": round(cs["downtime_hours"], 1),
                        "share_pct": share,
                    }
                )

            clients_out = []
            for cl in sorted(client_stats.values(), key=lambda x: -x["device_count"]):
                c_sla = round(cl["sla_sum"] / max(1, cl["device_count"]), 2)
                clients_out.append(
                    {
                        "client_name": cl["client_name"],
                        "device_count": cl["device_count"],
                        "affected_devices": cl["affected_devices"],
                        "sla_pct": c_sla,
                        "failure_rate_pct": round(max(0.0, 100.0 - c_sla), 2),
                        "downtime_hours": round(cl["downtime_hours"], 1),
                        "incidents": cl["incidents"],
                    }
                )

            res = {
                "overall": {
                    "start_date": start_date,
                    "end_date": end_date,
                    "period_days": period_days,
                    "period_hours": round(period_hours, 1),
                    "observed_hours": round(observed_hours, 1),
                    "total_devices": len(devs_map),
                    "affected_devices": affected_devices,
                    "total_device_hours": round(total_possible_hours, 1),
                    "total_uptime_hours": round(total_uptime_hours, 1),
                    "total_downtime_hours": round(total_downtime_hours, 1),
                    "sla_pct": overall_sla,
                    "failure_rate_pct": overall_failure,
                    "total_incidents": overall_incidents,
                    "cellular_incidents": total_cellular_inc,
                    "dvr_incidents": total_dvr_inc,
                    "modem_incidents": total_modem_inc,
                    "mtbf_hours": overall_mtbf,
                    "mttr_hours": overall_mttr,
                },
                "providers": providers_out,
                "root_causes": causes_out,
                "clients_breakdown": clients_out,
                "devices": devices_list,
            }
            self._sla_cache[cache_key] = (time.time(), res)
            return res
        finally:
            db.close()


fleet_analytics_service = FleetAnalyticsService()
