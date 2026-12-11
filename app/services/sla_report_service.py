import os
import json
import time
import io
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone, timedelta

logger = logging.getLogger(__name__)


class SLAReportService:
    """
    Fleet-wide Service Level Agreement (SLA) & Availability Report Service.
    Aggregates multi-dimensional uptime & performance metrics:
    - Location, Type, Customer ("-")
    - Smartbox Device: Status (Online/Offline), Uptime %
    - DVR Surveillance: Status (Working/Not Working), Uptime %
    - Network (Cellular): Status (Working/Not Working), Uptime %
    - Overall SLA: Combined Uptime % (Avg of 3), Failure Rate % (100% - SLA)
    """

    def __init__(self):
        self._live_gateways: Dict[str, Dict[str, Any]] = {}
        self._device_locations: Dict[str, str] = {}
        self._report_cache: Dict[str, Any] = {}
        self._inactive_count_cache: tuple = (0.0, 0)
        self._load_persisted_telemetry()

    def _cache_path(self) -> str:
        base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(base_dir, "telemetry_cache.json")

    def _load_persisted_telemetry(self):
        """Loads cached real telemetry snapshots using centralized loader (PostgreSQL primary / disk fallback)."""
        from app.services.telemetry_loader import get_initial_telemetry_payloads, get_cached_inactive_gateways
        self._inactive_gateways = get_cached_inactive_gateways()
        payloads = get_initial_telemetry_payloads()
        for p in payloads:
            dev_id = p.get("device_id")
            if dev_id and p.get("location"):
                self._device_locations[dev_id] = p["location"]
            self.update_from_telemetry(p, compute_sla=False)
        logger.info(f"SLAReportService: Hydrated {len(self._live_gateways)} gateway(s)")

    def reload_telemetry_cache(self):
        """Flushes in-memory gateway states and reloads fresh telemetry from PostgreSQL."""
        self._live_gateways.clear()
        self._device_locations.clear()
        self._load_persisted_telemetry()
        logger.info(f"SLAReportService: Telemetry reloaded. Active live gateways: {len(self._live_gateways)}")

    def update_from_telemetry(self, nms_payload: Dict[str, Any], compute_sla: bool = False):
        """Ingests live MQTT telemetry and caches device reference for SLA report."""
        device_id = nms_payload.get("device_id")
        if not device_id:
            return
        dev_uuid = str(nms_payload.get("device_uuid", ""))
        inactives = getattr(self, "_inactive_gateways", None)
        if inactives and (device_id in inactives or (dev_uuid and dev_uuid in inactives)):
            return

        gw_sys = nms_payload.get("gateway_system", {})
        hw = gw_sys.get("hardware", {})

        from app.services.sla_calculator_service import sla_calculator_service
        box_type = sla_calculator_service.resolve_device_type(nms_payload, device_id)

        dev_loc = getattr(self, "_device_locations", {}).get(device_id)
        if not dev_loc:
            try:
                from app.services.telemetry_loader import get_device_metadata_cache
                dev_meta = get_device_metadata_cache().get(device_id)
                if dev_meta and dev_meta.get("location"):
                    dev_loc = dev_meta["location"]
                    self._device_locations[device_id] = dev_loc
            except Exception:
                pass

        location_name = (
            dev_loc
            or nms_payload.get("location")
            or nms_payload.get("location_name")
            or nms_payload.get("site_name")
            or nms_payload.get("site_info", {}).get("location_name")
            or f"Gateway {device_id}"
        )
        if device_id and location_name and not location_name.startswith("Gateway "):
            self._device_locations[device_id] = location_name

        last_update = nms_payload.get("datetime_utc7") or nms_payload.get("recorded_at") or "-"
        existing_cust = self._live_gateways.get(device_id, {}).get("customer")
        customer = nms_payload.get("customer") or (existing_cust if existing_cust and existing_cust != "-" else None) or "-"
        device_uuid = nms_payload.get("device_uuid") or str(device_id)

        self._live_gateways[device_id] = {
            "device_id": device_id,
            "device_uuid": device_uuid,
            "id": device_id,
            "location": location_name,
            "type": box_type,
            "customer": customer,
            "hardware_model": hw.get("model") or hw.get("type") or "-",
            "last_update": last_update,
            "raw": nms_payload,
        }

    def get_report(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        sla_status: Optional[str] = None,
        date_range: Optional[str] = None,
        client: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = "desc",
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """
        Calculates and paginates comprehensive SLA compliance report.
        """
        from app.services.sla_calculator_service import sla_calculator_service, get_default_period_str
        from app.services.system_health_service import system_health_service
        from app.services.dvr_service import dvr_service
        from app.services.cellular_service import cellular_service
        from app.services.health_report_service import health_report_service
        from app.services.dvr_report_service import dvr_report_service
        from app.services.cellular_report_service import cellular_report_service

        req_dr = date_range or get_default_period_str()

        # Fast 60-second cache for full-fleet SLA evaluation (keyed by filter criteria; sorting & pagination run live)
        cache_key = (
            req_dr,
            (search or "").strip().lower(),
            (gateway_type or "").strip().lower(),
            (sla_status or "").strip().lower(),
            (client or "").strip().lower(),
        )
        now_cache_ts = time.time()
        cached_entry = getattr(self, "_report_cache", {}).get(cache_key)
        if cached_entry and (now_cache_ts - cached_entry["ts"]) < 180.0:
            rows_work = [dict(r) for r in cached_entry["rows"]]
            if sort_by and sort_by.strip():
                sb = sort_by.strip().lower()
                rev = str(sort_dir or "desc").lower() == "desc"

                def _cached_sort_key(row: Dict[str, Any]):
                    if sb == "location":
                        return str(row.get("location") or "").lower()
                    if sb in ("customer", "client"):
                        return str(row.get("customer") or "").lower()
                    if sb in ("type", "tipe"):
                        return str(row.get("type") or "").lower()
                    if sb == "smartbox_status":
                        return 2 if row.get("smartbox_status") == "Online" else 0
                    if sb == "dvr_status":
                        st = row.get("dvr_status")
                        return 2 if st in ("Connected", "Online") else (1 if st == "-" else 0)
                    if sb == "network_status":
                        st = row.get("network_status")
                        return 2 if st in ("Connected", "Online") else (1 if st == "-" else 0)
                    if sb in ("smartbox_uptime_pct", "dvr_uptime_pct", "network_uptime_pct", "sla_uptime_pct", "sla_failure_rate_pct"):
                        v = row.get(sb)
                        return float(v) if v is not None else -1.0
                    return float(row.get("sla_uptime_pct") or 0.0)

                rows_work.sort(key=_cached_sort_key, reverse=rev)

            tot_c = len(rows_work)
            tot_p = max(1, (tot_c + page_size - 1) // page_size)
            cur_p = max(1, min(page, tot_p))
            s_i = (cur_p - 1) * page_size
            e_i = min(s_i + page_size, tot_c)
            pg_rows = rows_work[s_i:e_i]
            for r_i, rg in enumerate(pg_rows, start=s_i + 1):
                rg["no"] = r_i
            return {
                "gateways": pg_rows,
                "summary": cached_entry["summary"],
                "pagination": {
                    "total_items": tot_c,
                    "total_pages": tot_p,
                    "current_page": cur_p,
                    "page_size": page_size,
                    "showing_start": s_i + 1 if tot_c > 0 else 0,
                    "showing_end": e_i,
                },
                "client_options": cached_entry["client_options"],
            }

        all_items = list(self._live_gateways.values())

        # Filtering
        filtered: List[Dict[str, Any]] = []
        for g in all_items:
            # Search filter
            if search:
                s_lower = search.lower().strip()
                if (
                    s_lower not in g.get("location", "").lower()
                    and s_lower not in g.get("device_id", "").lower()
                    and s_lower not in str(g.get("customer", "")).lower()
                    and s_lower not in str(g.get("client_name", "")).lower()
                ):
                    continue

            # Type filter
            if gateway_type and gateway_type.lower() not in ["all", "all types"]:
                if gateway_type.lower() not in g["type"].lower():
                    continue

            # Client filter
            if client and isinstance(client, str) and client not in ["Semua Client", "All", "All Clients"]:
                c_low = client.lower().strip()
                cust = str(g.get("customer", "")).lower()
                cl_name = str(g.get("client_name", "")).lower()
                if c_low != cust and c_low != cl_name and c_low not in cust:
                    continue

            filtered.append(g)

        # Sort alphabetically by location
        filtered.sort(key=lambda x: x["location"].lower())

        total_items = len(filtered)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        cur_page = max(1, min(page, total_pages))

        start_idx = (cur_page - 1) * page_size
        end_idx = min(start_idx + page_size, total_items)
        page_items = filtered[start_idx:end_idx]

        # 1. Sync real-time freshness across all 3 domain services right now
        try:
            system_health_service._sync_freshness()
            dvr_service._sync_freshness()
            cellular_service._sync_freshness()
        except Exception as sync_err:
            logger.debug(f"Freshness sync error: {sync_err}")

        # Preload incident alerts for ALL filtered devices in one single SQL query so Summary KPIs cover full fleet
        filtered_dev_ids = [item["device_id"] for item in filtered]
        preloaded_alerts = sla_calculator_service.preload_alerts_for_devices(filtered_dev_ids, date_range_str=req_dr)

        all_sla_rows: List[Dict[str, Any]] = []
        for idx, item in enumerate(filtered):
            dev_id = item["device_id"]
            live_pl = item.get("raw") or health_report_service._live_gateways.get(dev_id, {}).get("raw_payload")

            # 1. Device / SmartBox SLA (exclude_device_offline=False -> 100% parity with Report System Health)
            sla_dev = sla_calculator_service.calculate_device_sla(
                device_id=dev_id,
                live_payload=live_pl,
                date_range_str=req_dr,
                skip_history_rows=True,
                preloaded_alerts=preloaded_alerts.get(dev_id, []),
                exclude_device_offline=False,
            )
            # 2. Subsystem SLA for DVR & Network (exclude_device_offline=True -> 100% parity with Report DVR & Report Cellular)
            sla_sub = sla_calculator_service.calculate_device_sla(
                device_id=dev_id,
                live_payload=live_pl,
                date_range_str=req_dr,
                skip_history_rows=True,
                preloaded_alerts=preloaded_alerts.get(dev_id, []),
                exclude_device_offline=True,
            )

            # Pillar 1: Device Uptime (matches Report System Health 100%)
            gw_sla = float(sla_dev.get("gateway_sla_pct", 100.0))
            sb_dur = str(sla_dev.get("gateway_uptime_str") or "0m")

            # Pillar 2: DVR Uptime (matches Report DVR 100%: (CPU-DVR + Camera Status + Recording) / 3)
            d_entry = dvr_report_service._live_gateways.get(dev_id, {})
            d_item = d_entry.get("report_item") or {}
            live_prop = live_pl.get("property") if isinstance(live_pl, dict) else None
            has_dvr = (d_item.get("has_dvr", True) is not False) and (
                not isinstance(live_prop, dict) or live_prop.get("has_dvr") is not False
            )

            # Pillar 3: Network / Cellular Uptime (matches Report Cellular 100%: (CPU-Modem + Network) / 2)
            cpu_modem_sr = float(sla_sub.get("gateway_sla_pct", 100.0))
            net_conn_sr = float(sla_sub.get("cellular_sla_pct", 100.0))
            cel_sla = round((cpu_modem_sr + net_conn_sr) / 2.0, 1)
            cel_dur = str(sla_sub.get("cellular_uptime_str") or "0m")

            if not has_dvr:
                dvr_sla = None
                dvr_dur = "-"
                # Composite Overall SLA % = average of active pillars only (Device + Cellular)
                sla_uptime = round((gw_sla + cel_sla) / 2.0, 2)
            else:
                cpu_dvr_sr = float(sla_sub.get("cpu_dvr_success_rate", sla_sub.get("gateway_sla_pct", 100.0)))
                rec_sr = float(sla_sub.get("dvr_sla_pct", 100.0))
                cam_tot = d_item.get("kamera_total", 0)
                cam_on = d_item.get("kamera_online", 0)
                sub_obs_min = float((sla_sub.get("daily_summary") or {}).get("total_obs_min", 0.0) or 0.0)
                if sub_obs_min <= 0.0:
                    cam_sr = 0.0
                else:
                    cam_sr = round(min(100.0, (cam_on / max(1, cam_tot)) * 100.0), 1) if cam_tot > 0 else 100.0
                dvr_sla = round(min(100.0, (cpu_dvr_sr + cam_sr + rec_sr) / 3.0), 1)
                dvr_dur = str(sla_sub.get("dvr_uptime_str") or d_item.get("cpu_dvr_uptime") or "0m")
                # Composite Overall SLA % = average of Device, DVR, Network
                sla_uptime = round((gw_sla + cel_sla + dvr_sla) / 3.0, 2)
            sla_fail_rate = round(max(0.0, 100.0 - sla_uptime), 2)

            # REAL-TIME / CURRENT STATUS — Strictly independent per scope:
            # 1. Device Status: Online / Offline (15-minute heartbeat freshness)
            live_health = system_health_service._live_gateways.get(dev_id, {})
            sb_live_status = (
                live_health.get("table_item", {}).get("status")
                or live_health.get("status")
                or "Offline"
            )
            smartbox_status = "Online" if sb_live_status == "Online" else "Offline"

            # 2. DVR & Cellular Status: Connected / Not Connected from each subsystem's own telemetry scope
            # (completely independent of Device Online/Offline)
            cpu_modem_up, network_up, cpu_dvr_up, _is_rec = sla_calculator_service.evaluate_record_status(live_pl)
            dvr_status = "Not Installed" if not has_dvr else ("Connected" if cpu_dvr_up else "Not Connected")
            network_status = "Connected" if (cpu_modem_up and network_up) else "Not Connected"

            # SLA Status filter check if applied (Unified 98.0% threshold)
            if sla_status:
                s_stat = sla_status.lower().strip()
                if s_stat in ["meet", "meet sla", "good", "achieved"] and sla_uptime < 98.0:
                    continue
                if s_stat in ["breach", "breach sla", "warning", "critical", "not achieved"] and sla_uptime >= 98.0:
                    continue

            all_sla_rows.append({
                "no": idx + 1,
                "id": dev_id,
                "device_uuid": item.get("device_uuid", dev_id),
                "location": item["location"],
                "type": item["type"],
                "customer": item.get("customer", "-"),
                "hardware_model": item.get("hardware_model", "-"),

                # Smartbox
                "smartbox_status": smartbox_status,
                "smartbox_uptime_pct": round(gw_sla, 1),
                "smartbox_uptime_duration": sb_dur,

                # DVR
                "dvr_status": dvr_status,
                "dvr_uptime_pct": round(dvr_sla, 1) if dvr_sla is not None else None,
                "dvr_uptime_duration": dvr_dur,

                # Network
                "network_status": network_status,
                "network_uptime_pct": round(cel_sla, 1),
                "network_uptime_duration": cel_dur,

                # SLA
                "sla_uptime_pct": sla_uptime,
                "sla_failure_rate_pct": sla_fail_rate,

                # Legacy & detail metadata
                "overall_sla_pct": sla_uptime,
                "gateway_sla_pct": gw_sla,
                "cellular_sla_pct": cel_sla,
                "dvr_sla_pct": dvr_sla,
                "gateway_uptime_str": sb_dur,
                "gateway_offline_str": str(sla_dev.get("gateway_offline_str", "0m")),
                "cellular_uptime_str": cel_dur,
                "cellular_offline_str": str(sla_sub.get("cellular_offline_str", "0m")),
                "dvr_uptime_str": dvr_dur,
                "dvr_offline_str": str(sla_sub.get("dvr_offline_str", "0m")),
                "events_count": len(sla_dev.get("trouble_events", [])),
                "last_update": item.get("last_update", "-"),
            })

        # Server-side sorting across full filtered fleet
        if sort_by and sort_by.strip():
            sb = sort_by.strip().lower()
            rev = str(sort_dir or "desc").lower() == "desc"

            def _sla_sort_key(row: Dict[str, Any]):
                if sb == "location":
                    return str(row.get("location") or "").lower()
                if sb in ("customer", "client"):
                    return str(row.get("customer") or "").lower()
                if sb in ("type", "tipe"):
                    return str(row.get("type") or "").lower()
                if sb == "smartbox_status":
                    return 2 if row.get("smartbox_status") == "Online" else 0
                if sb == "dvr_status":
                    st = row.get("dvr_status")
                    return 2 if st in ("Connected", "Online") else (1 if st in ("-", "Not Installed") else 0)
                if sb == "network_status":
                    st = row.get("network_status")
                    return 2 if st in ("Connected", "Online") else (1 if st == "-" else 0)
                if sb in ("smartbox_uptime_pct", "dvr_uptime_pct", "network_uptime_pct", "sla_uptime_pct", "sla_failure_rate_pct"):
                    v = row.get(sb)
                    return float(v) if v is not None else -1.0
                return float(row.get("sla_uptime_pct") or 0.0)

            all_sla_rows.sort(key=_sla_sort_key, reverse=rev)

        # Paginate after full-fleet SLA evaluation & filtering
        total_items = len(all_sla_rows)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        cur_page = max(1, min(page, total_pages))
        start_idx = (cur_page - 1) * page_size
        end_idx = min(start_idx + page_size, total_items)
        report_gateways = all_sla_rows[start_idx:end_idx]
        for row_idx, rg in enumerate(report_gateways, start=start_idx + 1):
            rg["no"] = row_idx

        # Summary KPIs across the FULL filtered fleet (Unified 98.0% threshold)
        meet_sla_cnt = sum(1 for g in all_sla_rows if g["sla_uptime_pct"] >= 98.0)
        breach_sla_cnt = len(all_sla_rows) - meet_sla_cnt
        avg_sla_up = round(sum(g["sla_uptime_pct"] for g in all_sla_rows) / max(1, len(all_sla_rows)), 2)
        avg_sla_fail = round(sum(g["sla_failure_rate_pct"] for g in all_sla_rows) / max(1, len(all_sla_rows)), 2)
        avg_sb = round(sum(g["smartbox_uptime_pct"] for g in all_sla_rows) / max(1, len(all_sla_rows)), 2)
        dvr_valid_rows = [g for g in all_sla_rows if g.get("dvr_uptime_pct") is not None]
        avg_dvr = round(sum(g["dvr_uptime_pct"] for g in dvr_valid_rows) / max(1, len(dvr_valid_rows)), 2) if dvr_valid_rows else 0.0
        avg_net = round(sum(g["network_uptime_pct"] for g in all_sla_rows) / max(1, len(all_sla_rows)), 2)

        hitam_items = [g for g in all_sla_rows if "hitam" in g["type"].lower()]
        putih_items = [g for g in all_sla_rows if "putih" in g["type"].lower()]
        hitam_sla = round(sum(g["sla_uptime_pct"] for g in hitam_items) / max(1, len(hitam_items)), 2) if hitam_items else 100.0
        putih_sla = round(sum(g["sla_uptime_pct"] for g in putih_items) / max(1, len(putih_items)), 2) if putih_items else 100.0

        # 1. Total Locations (1 device = 1 site / location)
        tot_locations = len(all_sla_rows)

        # 2. Device Online & Offline counts
        dev_online = sum(1 for g in all_sla_rows if g["smartbox_status"] == "Online")
        dev_offline = len(all_sla_rows) - dev_online

        # 3. Total Camera (Online & real Offline, excluding unused channels)
        cam_tot = 0
        cam_on = 0
        cam_off = 0
        for g in all_sla_rows:
            did = g["id"]
            item_d = dvr_report_service._live_gateways.get(did, {}).get("report_item", {})
            t_c = int(item_d.get("kamera_total", 0))
            o_c = int(item_d.get("kamera_online", 0)) if g["smartbox_status"] == "Online" else 0
            off_c = int(item_d.get("kamera_offline", 0)) if g["smartbox_status"] == "Online" else t_c
            cam_tot += t_c
            cam_on += o_c
            cam_off += off_c

        # 4. Total Storage (Real NVR HDD Total Capacity & Used TB from dvr_service, zero fake 85% fallback)
        stor_tot_tb = 0.0
        stor_used_tb = 0.0
        for g in all_sla_rows:
            did = g["id"]
            rs = dvr_service._live_gateways.get(did, {}).get("detail", {}).get("recording_storage", {}) or {}
            cap_tb = float(rs.get("total_tb") or 0.0)
            usd_tb = float(rs.get("used_tb") or 0.0)
            if cap_tb <= 0:
                item_d = dvr_report_service._live_gateways.get(did, {}).get("report_item", {})
                st_str = str(item_d.get("storage_kapasitas", "0"))
                if "TB" in st_str:
                    try:
                        cap_tb = float(st_str.replace("TB", "").strip())
                        raw_pct = item_d.get("storage_terpakai_pct")
                        usd_tb = (cap_tb * float(raw_pct) / 100.0) if raw_pct is not None else 0.0
                    except Exception:
                        cap_tb = 0.0
            if cap_tb > 0:
                stor_tot_tb += cap_tb
                stor_used_tb += min(cap_tb, max(0.0, usd_tb))

        # 7 & 8. Real Deduplicated Incidents, MTTR, and MTBF computed in-memory from preloaded_alerts (zero redundant SQL)
        tot_incidents = 0
        tot_downtime_minutes = 0.0
        inactive_dev_count = 0
        obs_hours = 240.0
        try:
            start_dt, end_dt = sla_calculator_service._parse_date_range(req_dr)
            WIB = timezone(timedelta(hours=7))
            now_wib = datetime.now(timezone.utc).astimezone(WIB)
            if not start_dt or not end_dt:
                start_dt = datetime(now_wib.year, now_wib.month, 1, 0, 0, 0, tzinfo=WIB)
                end_dt = now_wib
            else:
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=WIB)
                if end_dt.tzinfo is None:
                    end_dt = end_dt.replace(tzinfo=WIB)
                end_dt = min(end_dt, now_wib)
            obs_hours = max(1.0, (end_dt - start_dt).total_seconds() / 3600.0)

            # Lightweight 60s-cached count of inactive devices in Postgres
            now_ts = time.time()
            cached_ts, cached_inact = getattr(self, "_inactive_count_cache", (0.0, 0))
            if (now_ts - cached_ts) < 60.0:
                inactive_dev_count = cached_inact
            else:
                from app.core.database import SessionLocal
                from app.models.gateway_models import Device
                from sqlalchemy import func
                db = SessionLocal()
                try:
                    inactive_dev_count = int(
                        db.query(func.count(Device.id))
                        .filter(Device.deleted_at.is_(None), Device.is_active.is_(False))
                        .scalar()
                        or 0
                    )
                    self._inactive_count_cache = (now_ts, inactive_dev_count)
                finally:
                    db.close()

            # Deduplicate Device Offline alerts (stored 3x across cpu_modem/cellular/cpu_dvr) in memory
            seen_offline_keys = set()
            for dev_id_key in filtered_dev_ids:
                for al in preloaded_alerts.get(dev_id_key, []):
                    if getattr(al, "deleted_at", None) is not None:
                        continue
                    d_low = str(getattr(al, "description", "") or "").lower()
                    is_off = any(
                        k in d_low
                        for k in ("gateway offline", "device offline", "telemetry disconnected", "telemetry stopped")
                    )
                    if is_off:
                        a_st = getattr(al, "start_time", None)
                        off_key = (dev_id_key, a_st.strftime("%Y-%m-%d %H:%M") if a_st else "")
                        if off_key in seen_offline_keys:
                            continue
                        seen_offline_keys.add(off_key)
                    tot_incidents += 1
                    tot_downtime_minutes += max(0.0, float(getattr(al, "duration_minutes", 0.0) or 0.0))
        except Exception as dbe:
            logger.warning(f"Could not compute incident alerts summary: {dbe}")

        # MTTR (Mean Time To Repair) = Total Downtime Minutes / Total Incidents
        mttr_min = round(tot_downtime_minutes / max(1, tot_incidents), 1) if tot_incidents > 0 else 0.0
        mttr_int = int(round(mttr_min))
        if mttr_int >= 60:
            mttr_h, mttr_m = mttr_int // 60, mttr_int % 60
            mttr_formatted = f"{mttr_h}h {mttr_m}m" if mttr_m else f"{mttr_h}h"
        else:
            mttr_formatted = f"{mttr_int}m"

        # MTBF (Mean Time Between Failures) = Total Fleet Uptime Hours / Total Incidents
        total_fleet_uptime_hours = max(0.0, (obs_hours * max(1, total_items)) - (tot_downtime_minutes / 60.0))
        mtbf_hrs = round(total_fleet_uptime_hours / max(1, tot_incidents), 1) if tot_incidents > 0 else round(obs_hours, 1)
        if mtbf_hrs >= 1.0:
            mtbf_formatted = f"{mtbf_hrs:.1f}h" if mtbf_hrs < 10 else f"{int(round(mtbf_hrs))}h"
        else:
            mtbf_formatted = f"{int(round(mtbf_hrs * 60))}m"

        summary = {
            "total_gateways": total_items,
            "total_locations": tot_locations,
            "inactive_devices_count": inactive_dev_count,
            "device_online_count": dev_online,
            "device_offline_count": dev_offline,
            "total_cameras": cam_tot,
            "cameras_online": cam_on,
            "cameras_offline": cam_off,
            "total_storage_tb": round(stor_tot_tb, 1),
            "storage_used_tb": round(stor_used_tb, 1),
            "avg_sla_uptime": avg_sla_up,
            "avg_sla_failure_rate": avg_sla_fail,
            "avg_smartbox_uptime": avg_sb,
            "avg_dvr_uptime": avg_dvr,
            "avg_network_uptime": avg_net,
            "total_incidents": tot_incidents,
            "mttr_minutes": mttr_min,
            "mttr_formatted": mttr_formatted,
            "mtbf_hours": mtbf_hrs,
            "mtbf_formatted": mtbf_formatted,
            "meet_sla_count": meet_sla_cnt,
            "breach_sla_count": breach_sla_cnt,
            "meet_sla_percent": round((meet_sla_cnt / max(1, len(all_sla_rows))) * 100.0, 1),
            "smartbox_hitam_sla": hitam_sla,
            "smartbox_putih_sla": putih_sla,
        }

        pagination = {
            "total_items": total_items,
            "total_pages": total_pages,
            "current_page": cur_page,
            "page_size": page_size,
            "showing_start": start_idx + 1 if total_items > 0 else 0,
            "showing_end": end_idx,
        }

        client_options = sorted(list({
            str(g.get("customer")).strip()
            for g in self._live_gateways.values()
            if g.get("customer") and g["customer"] != "-"
        }))

        # Store in 60s cache (keep max 12 filter keys)
        if not hasattr(self, "_report_cache"):
            self._report_cache = {}
        if len(self._report_cache) >= 12:
            self._report_cache.clear()
        self._report_cache[cache_key] = {
            "ts": time.time(),
            "rows": [dict(r) for r in all_sla_rows],
            "summary": summary,
            "client_options": client_options,
        }

        return {
            "gateways": report_gateways,
            "summary": summary,
            "pagination": pagination,
            "client_options": client_options,
        }

    def get_gateway_detail(self, gateway_id: str, date_range: Optional[str] = None) -> Dict[str, Any]:
        """
        Detailed SLA performance telemetry for a specific gateway:
        - Device profile & metadata
        - Individual and combined SLA metrics (Smartbox, DVR, Cellular)
        - SLA tolerance, target (99.5%), downtime analysis
        - Multi-day timeline / Daily SLA breakdown
        - Chronological trouble events list across all domains
        """
        from app.services.sla_calculator_service import sla_calculator_service, get_default_period_str
        from app.services.system_health_service import system_health_service
        from app.services.dvr_service import dvr_service
        from app.services.cellular_service import cellular_service
        from app.services.health_report_service import health_report_service
        from app.services.dvr_report_service import dvr_report_service
        from app.services.cellular_report_service import cellular_report_service

        target_g = None
        cleaned_id = gateway_id.strip().lower()

        for gid, data in self._live_gateways.items():
            g_low = gid.strip().lower()
            g_uuid = str(data.get("device_uuid") or "").strip().lower()
            if g_low == cleaned_id or (g_uuid and g_uuid == cleaned_id) or cleaned_id in g_low or g_low in cleaned_id:
                target_g = data
                break

        if not target_g and self._live_gateways:
            target_g = next(iter(self._live_gateways.values()))

        req_period = date_range or get_default_period_str()
        dev_id = target_g.get("device_id", gateway_id) if target_g else gateway_id
        location = target_g.get("location", f"Device {gateway_id}") if target_g else f"Device {gateway_id}"
        gw_type = target_g.get("type", "Hitam") if target_g else "Hitam"
        customer = target_g.get("customer", "-") if target_g else "-"
        hw_model = (target_g.get("hardware_model") if target_g else None) or "-"

        # Calculate SLA details with 100% parity across all 3 reports
        live_pl = (
            (target_g.get("raw") if target_g else None)
            or health_report_service._live_gateways.get(dev_id, {}).get("raw_payload")
        )
        sla_dev = sla_calculator_service.calculate_device_sla(
            dev_id,
            live_payload=live_pl,
            date_range_str=req_period,
            skip_history_rows=True,
            exclude_device_offline=False,
        )
        sla_sub = sla_calculator_service.calculate_device_sla(
            dev_id,
            live_payload=live_pl,
            date_range_str=req_period,
            skip_history_rows=True,
            exclude_device_offline=True,
        )

        # 1. Domain-specific uptime percentages (100% identical to Report Health, Report DVR, Report Cellular)
        gw_sla = float(sla_dev.get("gateway_sla_pct", 100.0))
        sb_dur = str(sla_dev.get("gateway_uptime_str") or "0m")

        d_entry = dvr_report_service._live_gateways.get(dev_id, {})
        d_item = d_entry.get("report_item") or {}
        live_prop = live_pl.get("property") if isinstance(live_pl, dict) else None
        has_dvr = (d_item.get("has_dvr", True) is not False) and (
            not isinstance(live_prop, dict) or live_prop.get("has_dvr") is not False
        )

        cpu_modem_sr = float(sla_sub.get("gateway_sla_pct", 100.0))
        net_conn_sr = float(sla_sub.get("cellular_sla_pct", 100.0))
        cel_sla = round((cpu_modem_sr + net_conn_sr) / 2.0, 1)
        cel_dur = str(sla_sub.get("cellular_uptime_str") or "0m")

        if not has_dvr:
            dvr_sla = None
            dvr_dur = "-"
            sla_uptime = round((gw_sla + cel_sla) / 2.0, 2)
        else:
            cpu_dvr_sr = float(sla_sub.get("cpu_dvr_success_rate", sla_sub.get("gateway_sla_pct", 100.0)))
            rec_sr = float(sla_sub.get("dvr_sla_pct", 100.0))
            cam_tot = d_item.get("kamera_total", 0)
            cam_on = d_item.get("kamera_online", 0)
            sub_obs_min = float((sla_sub.get("daily_summary") or {}).get("total_obs_min", 0.0) or 0.0)
            if sub_obs_min <= 0.0:
                cam_sr = 0.0
            else:
                cam_sr = round(min(100.0, (cam_on / max(1, cam_tot)) * 100.0), 1) if cam_tot > 0 else 100.0
            dvr_sla = round(min(100.0, (cpu_dvr_sr + cam_sr + rec_sr) / 3.0), 1)
            dvr_dur = str(sla_sub.get("dvr_uptime_str") or d_item.get("cpu_dvr_uptime") or "0m")
            sla_uptime = round((gw_sla + cel_sla + dvr_sla) / 3.0, 2)

        sla_failure = round(max(0.0, 100.0 - sla_uptime), 2)
        meets_sla = sla_uptime >= 98.0  # Threshold is 98%

        # Real-time Status — Strictly independent per scope matching table
        live_health = system_health_service._live_gateways.get(dev_id, {})
        sb_live_status = (
            live_health.get("table_item", {}).get("status")
            or live_health.get("status")
            or "Offline"
        )
        smartbox_status = "Online" if sb_live_status == "Online" else "Offline"

        cpu_modem_up, network_up, cpu_dvr_up, _is_rec = sla_calculator_service.evaluate_record_status(live_pl)
        dvr_status = "Not Installed" if not has_dvr else ("Connected" if cpu_dvr_up else "Not Connected")
        network_status = "Connected" if (cpu_modem_up and network_up) else "Not Connected"

        # Merge Daily Breakdown: Device (sla_dev) + DVR & Network (sla_sub)
        bd_dev = sla_dev.get("daily_breakdown", []) or []
        bd_sub_map = {str(r.get("date")): r for r in (sla_sub.get("daily_breakdown", []) or [])}
        daily_breakdown = []
        for r_dev in bd_dev:
            row_m = dict(r_dev)
            r_sub = bd_sub_map.get(str(r_dev.get("date")))
            if r_sub:
                for k_sub in (
                    "cellular_uptime_min",
                    "cellular_downtime_min",
                    "cellular_success_rate",
                    "cellular_sla_diff",
                    "cellular_status_sla",
                    "cpu_dvr_uptime_min",
                    "cpu_dvr_downtime_min",
                    "cpu_dvr_success_rate",
                    "cpu_dvr_sla_diff",
                    "cpu_dvr_status_sla",
                    "rec_uptime_min",
                    "rec_downtime_min",
                    "rec_success_rate",
                    "rec_sla_diff",
                    "rec_status_sla",
                ):
                    if k_sub in r_sub:
                        row_m[k_sub] = r_sub[k_sub]
            daily_breakdown.append(row_m)

        # Combine Trouble Events: Device System (from sla_dev) + DVR & Network (from sla_sub)
        dev_sys_events = health_report_service._filter_system_events(sla_dev.get("trouble_events", []))
        sub_events = []
        for ev in (sla_sub.get("trouble_events", []) or []):
            ev_c = dict(ev)
            for fk in ("title", "description", "cause", "reason"):
                if ev_c.get(fk):
                    ev_c[fk] = health_report_service._normalize_device_wording(ev_c[fk])
            sub_events.append(ev_c)
        trouble_events = dev_sys_events + sub_events
        trouble_events.sort(key=lambda x: float(x.get("epoch") or 0.0), reverse=True)
        for idx_e, ev_e in enumerate(trouble_events, 1):
            ev_e["no"] = idx_e

        daily_summary = sla_dev.get("daily_summary")

        return {
            "id": dev_id,
            "device_uuid": target_g.get("device_uuid", dev_id) if target_g else dev_id,
            "location": location,
            "type": gw_type,
            "customer": customer,
            "hardware_model": hw_model,
            "status": smartbox_status,
            "period": req_period,
            "period_hours": sla_dev.get("period_hours_str", "0h 00m"),
            "sla_target": 98.0,
            "sla_uptime_pct": sla_uptime,
            "sla_failure_rate_pct": sla_failure,
            "meets_sla": meets_sla,
            "smartbox_status": smartbox_status,
            "smartbox_uptime_pct": round(gw_sla, 1),
            "smartbox_uptime_duration": sb_dur,
            "smartbox_offline_duration": sla_dev.get("gateway_offline_str", "0m"),
            "dvr_status": dvr_status,
            "dvr_uptime_pct": round(dvr_sla, 1) if dvr_sla is not None else None,
            "dvr_uptime_duration": dvr_dur,
            "dvr_offline_duration": "-" if not has_dvr else sla_sub.get("dvr_offline_str", "0m"),
            "network_status": network_status,
            "network_uptime_pct": round(cel_sla, 1),
            "network_uptime_duration": cel_dur,
            "network_offline_duration": sla_sub.get("cellular_offline_str", "0m"),
            "trouble_events": trouble_events,
            "daily_breakdown": daily_breakdown,
            "daily_summary": daily_summary,
            "timeline_tracks": sla_dev.get("timeline_tracks", []),
        }

    def export_detail_pdf(self, gateway_id: str, date_range: Optional[str] = None) -> io.BytesIO:
        """Export executive SLA Detail PDF for a single device."""
        from app.utils.export.pdf_builder import build_sla_detail_pdf
        detail = self.get_gateway_detail(gateway_id, date_range=date_range)
        return build_sla_detail_pdf(detail, gateway_id, date_range=date_range)

    def export_excel(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        sla_status: Optional[str] = None,
        date_range: Optional[str] = None,
        client: Optional[str] = None,
    ) -> io.BytesIO:
        """Exports SLA compliance report to professional Excel spreadsheet (.xlsx) matching client visual spec"""
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

        report = self.get_report(
            search=search,
            gateway_type=gateway_type,
            sla_status=sla_status,
            date_range=date_range,
            client=client,
            page=1,
            page_size=5000,
        )

        gateways = report.get("gateways", [])
        summary = report.get("summary", {})

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Report SLA"
        ws.views.sheetView[0].showGridLines = True

        # Styles
        title_font = Font(name="Segoe UI", size=15, bold=True, color="1E293B")
        sub_font = Font(name="Segoe UI", size=9, color="64748B")
        header_font = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
        sub_hdr_font = Font(name="Segoe UI", size=9, bold=True, color="334155")
        row_font = Font(name="Segoe UI", size=9)
        red_font = Font(name="Segoe UI", size=9, bold=True, color="E11D48")
        green_font = Font(name="Segoe UI", size=9, bold=True, color="16A34A")

        # Color fills matching UI mockup
        sb_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")  # Blue
        dvr_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid") # Green
        net_fill = PatternFill(start_color="F3E8FF", end_color="F3E8FF", fill_type="solid") # Purple
        sla_fill = PatternFill(start_color="FEF9C3", end_color="FEF9C3", fill_type="solid") # Yellow
        hdr_base_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

        thin_border = Border(
            left=Side(style="thin", color="CBD5E1"),
            right=Side(style="thin", color="CBD5E1"),
            top=Side(style="thin", color="CBD5E1"),
            bottom=Side(style="thin", color="CBD5E1")
        )

        # Title
        ws["A1"] = "REPORT SERVICE LEVEL AGREEMENT(SLA)"
        ws["A1"].font = title_font
        ws["A2"] = f"Generated: {datetime.now().strftime('%d %b %Y %H:%M:%S')} WIB | Period: {date_range or 'Current Month'}"
        ws["A2"].font = sub_font

        # Summary KPIs row 4-5 with dynamic Excel Formulas and color-coded theme
        last_row = max(9, 8 + len(gateways))

        dev_hdr_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
        dev_val_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

        sla_hdr_fill = PatternFill(start_color="FEF9C3", end_color="FEF9C3", fill_type="solid")
        sla_val_fill = PatternFill(start_color="FEFCE8", end_color="FEFCE8", fill_type="solid")

        fail_hdr_fill = PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid")
        fail_val_fill = PatternFill(start_color="FFF1F2", end_color="FFF1F2", fill_type="solid")

        sb_hdr_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
        sb_val_fill = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")

        dvr_hdr_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
        dvr_val_fill = PatternFill(start_color="F0FDF4", end_color="F0FDF4", fill_type="solid")

        net_hdr_fill = PatternFill(start_color="F3E8FF", end_color="F3E8FF", fill_type="solid")
        net_val_fill = PatternFill(start_color="FAF5FF", end_color="FAF5FF", fill_type="solid")

        ws.merge_cells("A4:B4")
        ws.merge_cells("A5:B5")
        ws["A4"] = "TOTAL DEVICE"
        ws["A5"] = f"{len(gateways)} Device"

        ws.merge_cells("C4:D4")
        ws.merge_cells("C5:D5")
        ws["C4"] = "AVERAGE SLA UPTIME"
        ws["C5"] = f"=AVERAGE(K9:K{last_row})" if gateways else 1.0
        ws["C5"].number_format = '0.00%'

        ws.merge_cells("E4:F4")
        ws.merge_cells("E5:F5")
        ws["E4"] = "FAILURE RATE"
        ws["E5"] = f"=AVERAGE(L9:L{last_row})" if gateways else 0.0
        ws["E5"].number_format = '0.00%'

        ws.merge_cells("G4:H4")
        ws.merge_cells("G5:H5")
        ws["G4"] = "DEVICE UPTIME"
        ws["G5"] = f"=AVERAGE(F9:F{last_row})" if gateways else 1.0
        ws["G5"].number_format = '0.0%'

        ws.merge_cells("I4:J4")
        ws.merge_cells("I5:J5")
        ws["I4"] = "DVR UPTIME"
        ws["I5"] = f"=AVERAGE(H9:H{last_row})" if gateways else 1.0
        ws["I5"].number_format = '0.0%'

        ws.merge_cells("K4:L4")
        ws.merge_cells("K5:L5")
        ws["K4"] = "CELLULAR UPTIME"
        ws["K5"] = f"=AVERAGE(J9:J{last_row})" if gateways else 1.0
        ws["K5"].number_format = '0.0%'

        kpi_groups = [
            ("A", "B", dev_hdr_fill, dev_val_fill, "475569", "0F172A"),
            ("C", "D", sla_hdr_fill, sla_val_fill, "854D0E", "A16207"),
            ("E", "F", fail_hdr_fill, fail_val_fill, "9F1239", "E11D48"),
            ("G", "H", sb_hdr_fill, sb_val_fill, "1E40AF", "1D4ED8"),
            ("I", "J", dvr_hdr_fill, dvr_val_fill, "166534", "15803D"),
            ("K", "L", net_hdr_fill, net_val_fill, "6B21A8", "7E22CE"),
        ]
        for c1, c2, h_fill, v_fill, h_col, v_col in kpi_groups:
            ws[f"{c1}4"].font = Font(name="Segoe UI", size=8, bold=True, color=h_col)
            ws[f"{c1}4"].fill = h_fill
            ws[f"{c2}4"].fill = h_fill
            ws[f"{c1}4"].alignment = Alignment(horizontal="center", vertical="center")
            ws[f"{c1}4"].border = thin_border
            ws[f"{c2}4"].border = thin_border

            ws[f"{c1}5"].font = Font(name="Segoe UI", size=11, bold=True, color=v_col)
            ws[f"{c1}5"].fill = v_fill
            ws[f"{c2}5"].fill = v_fill
            ws[f"{c1}5"].alignment = Alignment(horizontal="center", vertical="center")
            ws[f"{c1}5"].border = thin_border
            ws[f"{c2}5"].border = thin_border

        # Level 1 Table Header Row 7 (Location · Client · Type)
        ws["A7"] = "No"
        ws["B7"] = "Location"
        ws["C7"] = "Client"
        ws["D7"] = "Type"
        ws.merge_cells("A7:A8")
        ws.merge_cells("B7:B8")
        ws.merge_cells("C7:C8")
        ws.merge_cells("D7:D8")

        for c_let in ["A", "B", "C", "D"]:
            c = ws[f"{c_let}7"]
            c.font = Font(name="Segoe UI", size=10, bold=True, color="0F172A")
            c.fill = hdr_base_fill
            c.alignment = Alignment(horizontal="center", vertical="center")

        # Device Group E-F
        ws.merge_cells("E7:F7")
        ws["E7"] = "Device"
        ws["E7"].font = Font(name="Segoe UI", size=10, bold=True, color="1E40AF")
        ws["E7"].fill = sb_fill
        ws["E7"].alignment = Alignment(horizontal="center")

        # DVR Group G-H
        ws.merge_cells("G7:H7")
        ws["G7"] = "DVR"
        ws["G7"].font = Font(name="Segoe UI", size=10, bold=True, color="166534")
        ws["G7"].fill = dvr_fill
        ws["G7"].alignment = Alignment(horizontal="center")

        # Cellular Group I-J
        ws.merge_cells("I7:J7")
        ws["I7"] = "Cellular"
        ws["I7"].font = Font(name="Segoe UI", size=10, bold=True, color="6B21A8")
        ws["I7"].fill = net_fill
        ws["I7"].alignment = Alignment(horizontal="center")

        # SLA Group K-L
        ws.merge_cells("K7:L7")
        ws["K7"] = "SLA"
        ws["K7"].font = Font(name="Segoe UI", size=10, bold=True, color="854D0E")
        ws["K7"].fill = sla_fill
        ws["K7"].alignment = Alignment(horizontal="center")

        # Level 2 Sub-Headers Row 8
        sub_headers = [
            (5, "Status", sb_fill), (6, "Uptime", sb_fill),
            (7, "Status", dvr_fill), (8, "Uptime", dvr_fill),
            (9, "Status", net_fill), (10, "Uptime", net_fill),
            (11, "Uptime", sla_fill), (12, "Failure Rate", sla_fill),
        ]
        for col_idx, text, fill_bg in sub_headers:
            cell = ws.cell(row=8, column=col_idx, value=text)
            cell.font = sub_hdr_font
            cell.fill = fill_bg
            cell.alignment = Alignment(horizontal="center", vertical="center")

        # Table Rows
        for r_idx, g in enumerate(gateways, 9):
            ws.cell(row=r_idx, column=1, value=g.get("no", r_idx - 8)).alignment = Alignment(horizontal="center")
            ws.cell(row=r_idx, column=2, value=g.get("location")).alignment = Alignment(horizontal="left")
            ws.cell(row=r_idx, column=3, value=g.get("customer", "-")).alignment = Alignment(horizontal="center")
            ws.cell(row=r_idx, column=4, value=g.get("type")).alignment = Alignment(horizontal="center")
            ws.cell(row=r_idx, column=5, value=g.get("smartbox_status", "Offline")).alignment = Alignment(horizontal="center")
            
            c_sb = ws.cell(row=r_idx, column=6, value=round(float(g.get("smartbox_uptime_pct", 100.0)) / 100.0, 3))
            c_sb.number_format = '0.0%'
            c_sb.alignment = Alignment(horizontal="right")

            ws.cell(row=r_idx, column=7, value=g.get("dvr_status", "Not Connected")).alignment = Alignment(horizontal="center")
            dvr_val = g.get("dvr_uptime_pct")
            if dvr_val is None:
                c_dvr = ws.cell(row=r_idx, column=8, value="-")
                c_dvr.alignment = Alignment(horizontal="center")
            else:
                c_dvr = ws.cell(row=r_idx, column=8, value=round(float(dvr_val) / 100.0, 3))
                c_dvr.number_format = '0.0%'
                c_dvr.alignment = Alignment(horizontal="right")

            ws.cell(row=r_idx, column=9, value=g.get("network_status", "Not Connected")).alignment = Alignment(horizontal="center")
            c_net = ws.cell(row=r_idx, column=10, value=round(float(g.get("network_uptime_pct", 100.0)) / 100.0, 3))
            c_net.number_format = '0.0%'
            c_net.alignment = Alignment(horizontal="right")

            c_sla = ws.cell(row=r_idx, column=11, value=round(float(g.get("sla_uptime_pct", 100.0)) / 100.0, 4))
            c_sla.number_format = '0.00%'
            c_sla.alignment = Alignment(horizontal="right")
            c_sla.font = green_font if g.get("sla_uptime_pct", 100.0) >= 98.0 else red_font

            c_fail = ws.cell(row=r_idx, column=12, value=round(float(g.get("sla_failure_rate_pct", 0.0)) / 100.0, 4))
            c_fail.number_format = '0.00%'
            c_fail.alignment = Alignment(horizontal="right")
            c_fail.font = red_font if g.get("sla_failure_rate_pct", 0.0) > 2.0 else row_font

            for c_idx in range(1, 13):
                c = ws.cell(row=r_idx, column=c_idx)
                c.border = thin_border
                if c_idx not in [11, 12]:
                    c.font = row_font

        # Column widths (No column is made narrow as requested)
        ws.column_dimensions["A"].width = 6
        ws.column_dimensions["B"].width = 36
        ws.column_dimensions["C"].width = 16
        ws.column_dimensions["D"].width = 18
        ws.column_dimensions["E"].width = 13
        ws.column_dimensions["F"].width = 13
        ws.column_dimensions["G"].width = 13
        ws.column_dimensions["H"].width = 13
        ws.column_dimensions["I"].width = 13
        ws.column_dimensions["J"].width = 13
        ws.column_dimensions["K"].width = 14
        ws.column_dimensions["L"].width = 14

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        return output


sla_report_service = SLAReportService()
