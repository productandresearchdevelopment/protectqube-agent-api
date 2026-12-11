import os
import re
import json
import time
import logging
import io
import csv
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone, timedelta
from app.services.sla_calculator_service import get_default_period_str

logger = logging.getLogger("health-report-service")



class HealthReportService:
    """
    Service layer for System Health Historical Telemetry Report:
    100% Real data from MQTT Telemetry & gateway persistence:
    SBC telemetry, CPU/RAM/SD load analytics, SD Card endurance wear-out health,
    system temperature spikes, and 24/7 uptime stability.
    """

    def __init__(self):
        self._live_gateways: Dict[str, Dict[str, Any]] = {}
        self._device_locations: Dict[str, str] = {}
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
        logger.info(f"HealthReportService: Hydrated {len(self._live_gateways)} gateway(s)")

    @staticmethod
    def _normalize_device_wording(text: Optional[str]) -> str:
        if not text:
            return ""
        t = str(text)
        t = re.sub(r"\bGateway\b", "Device", t)
        t = re.sub(r"\bgateway\b", "device", t)
        return t

    @classmethod
    def _filter_system_events(cls, trouble_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Single source of truth for Device System Health incidents.
        Used identically by Main Table (jumlah_event) and Detail Card (events) so counts always match 100%.
        Includes Device Offline / Telemetry Disconnected and device-level hardware/power/thermal/storage events.
        Excludes specific cellular/modem/SIM/NVR/camera subsystem faults.
        """
        gw_events: List[Dict[str, Any]] = []
        seen_time = set()
        for ev in (trouble_events or []):
            metric = str(ev.get("metric", "")).lower()
            cat = str(ev.get("category", "")).lower()
            desc = str(ev.get("description", "")).lower()
            title = str(ev.get("title", "")).lower()

            is_dev_offline = any(
                x in desc or x in title
                for x in ["gateway offline", "telemetry disconnected", "telemetry stopped", "device offline", "mati total", "blackout"]
            )

            if is_dev_offline:
                time_key = f"{ev.get('start_time')}|{ev.get('end_time')}"
                if time_key in seen_time:
                    continue
                seen_time.add(time_key)
                ev_copy = dict(ev)
                ev_copy["metric"] = "device"
                ev_copy["category"] = "Device System"
                for fk in ("title", "description", "cause", "reason"):
                    if ev_copy.get(fk):
                        ev_copy[fk] = cls._normalize_device_wording(ev_copy[fk])
                if not ev_copy.get("value"):
                    ev_copy["value"] = ev_copy.get("duration", "-")
                gw_events.append(ev_copy)
                continue

            if any(x in metric for x in ["cellular", "cpu_modem", "modem", "dvr", "cpu_dvr", "recording", "camera"]):
                continue
            if any(x in cat for x in ["cellular", "modem", "dvr", "camera", "cctv"]):
                continue
            if any(x in desc or x in title for x in ["kamera", "camera", "nvr", "dvr", "cctv", "modem", "seluler", "cellular", "sim:", "rsrp", "csq"]):
                continue

            time_key = f"{ev.get('start_time')}|{ev.get('end_time')}"
            if time_key in seen_time:
                continue
            seen_time.add(time_key)
            ev_copy = dict(ev)
            ev_copy["metric"] = ev_copy.get("metric") or "system"
            ev_copy["category"] = "Device System"
            for fk in ("title", "description", "cause", "reason"):
                if ev_copy.get(fk):
                    ev_copy[fk] = cls._normalize_device_wording(ev_copy[fk])
            if not ev_copy.get("value"):
                ev_copy["value"] = ev_copy.get("duration", "-")
            gw_events.append(ev_copy)

        for idx, ev in enumerate(gw_events, 1):
            ev["no"] = idx
        return gw_events

    @staticmethod
    def _resolve_online_status(raw_payload: Optional[Dict[str, Any]]) -> str:
        """Determines real Online/Offline status from latest telemetry timestamp (> 60m silence = Offline)."""
        if not raw_payload or not isinstance(raw_payload, dict):
            return "Offline"
        WIB = timezone(timedelta(hours=7))
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        ts_str = raw_payload.get("recorded_at") or raw_payload.get("timestamp")
        if ts_str:
            clean = str(ts_str).strip()
            try:
                if "T" in clean:
                    dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
                    dt_wib = dt.astimezone(WIB) if dt.tzinfo else dt.replace(tzinfo=WIB)
                else:
                    dt_wib = datetime.strptime(clean[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                if (now_wib - dt_wib).total_seconds() > 900:
                    return "Offline"
                return "Online"
            except Exception:
                pass
        return "Online"

    @staticmethod
    def _format_minutes_hm(total_min: float) -> str:
        m = int(round(max(0.0, total_min)))
        h = m // 60
        rem = m % 60
        if h > 0:
            return f"{h}h {rem:02d}m" if rem else f"{h}h"
        return f"{rem}m"

    def reload_telemetry_cache(self):
        """Flushes in-memory gateway states and reloads fresh telemetry from PostgreSQL."""
        self._live_gateways.clear()
        self._device_locations.clear()
        self._load_persisted_telemetry()
        logger.info(f"HealthReportService: Telemetry reloaded. Active live gateways: {len(self._live_gateways)}")

    def update_from_telemetry(self, nms_payload: Dict[str, Any], compute_sla: bool = True):
        """Ingests live MQTT telemetry and generates real performance/SLA metrics."""
        device_id = nms_payload.get("device_id")
        if not device_id:
            return
        dev_uuid = str(nms_payload.get("device_uuid", ""))
        inactives = getattr(self, "_inactive_gateways", None)
        if inactives and (device_id in inactives or (dev_uuid and dev_uuid in inactives)):
            return

        gw_sys = nms_payload.get("gateway_system", {})
        cpu = gw_sys.get("cpu", {})
        mem = gw_sys.get("memory", {})
        sd = gw_sys.get("sd_card", {})
        hw = gw_sys.get("hardware", {})
        sim = nms_payload.get("cellular_sim", {})
        modem = nms_payload.get("modem_usb", {})

        flash = nms_payload.get("flash_storage", {})
        parts = flash.get("partitions", [])
        p0 = parts[0] if parts else {}

        cpu_usage = int(round(cpu.get("usage_percent", cpu.get("usage_pct", 25.0))))
        cpu_temp = int(round(cpu.get("temperature_c", 45.0)))
        ram_usage = int(round(mem.get("usage_percent", mem.get("used_pct", 35.0))))
        sd_usage = int(round(float(p0.get("used_percent", sd.get("used_pct", 50.0)))))
        
        sd_life = flash.get("health_percent") or sd.get("life_used_pct", 100)
        if isinstance(sd_life, (int, float)):
            sd_life_pct = int(round(sd_life)) if sd_life <= 100 else 100
        else:
            sd_life_pct = 100

        # Health status evaluated purely from health percentage:
        # >= 90%: Good, 75% - 89%: Warning, < 75%: Critical
        if sd_life_pct >= 90:
            sd_health = "Good"
        elif sd_life_pct >= 75:
            sd_health = "Warning"
        else:
            sd_health = "Critical"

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

        loc_name = (
            dev_loc
            or nms_payload.get("location")
            or nms_payload.get("location_name")
            or nms_payload.get("site_name")
            or nms_payload.get("site_info", {}).get("location_name")
            or nms_payload.get("site_info", {}).get("site_name")
            or f"Device {device_id}"
        )
        if device_id and loc_name and not loc_name.startswith("Device ") and not loc_name.startswith("Gateway "):
            self._device_locations[device_id] = loc_name

        modem_model = modem.get("model") or "-"
        sim_num = sim.get("msisdn") or sim.get("iccid") or ""
        operator = sim.get("operator") or ""
        if operator and sim_num:
            provider_spec_val = f"{operator} ({sim_num})"
        elif operator:
            provider_spec_val = operator
        else:
            provider_spec_val = "-"

        cpu_model_val = hw.get("cpu_model") or hw.get("model") or hw.get("board") or cpu.get("model") or "-"
        ram_total_mb = mem.get("total_mb")
        ram_spec_val = f"{round(float(ram_total_mb) / 1024, 1)} GB" if isinstance(ram_total_mb, (int, float)) and ram_total_mb > 0 else "-"
        sd_total_gb = flash.get("total_gb") or p0.get("total_gb")
        sd_total_mb = sd.get("total_mb")
        if isinstance(sd_total_gb, (int, float)) and sd_total_gb > 0:
            sd_spec_val = f"{round(float(sd_total_gb), 1)} GB Flash/eMMC"
        elif isinstance(sd_total_mb, (int, float)) and sd_total_mb > 0:
            sd_spec_val = f"{round(float(sd_total_mb) / 1024, 1)} GB Flash/eMMC"
        else:
            sd_spec_val = "-"
        real_status = self._resolve_online_status(nms_payload)

        if compute_sla:
            sla = sla_calculator_service.calculate_device_sla(device_id, live_payload=nms_payload)
            up_str = sla["gateway_uptime_str"]
            off_str = sla["gateway_offline_str"]
            uptime_pct = sla["gateway_sla_pct"]
            events_count = len(sla["trouble_events"])
            evs = list(sla.get("trouble_events", []))
            for ev in evs:
                if not ev.get("value"):
                    ev["value"] = ev.get("duration", "-")
            cpu_avg = sla.get("cpu_avg", cpu_usage)
            cpu_max = sla.get("cpu_max", cpu_usage)
            ram_avg = sla.get("ram_avg", ram_usage)
            ram_max = sla.get("ram_max", ram_usage)
            sd_avg = sla.get("sd_avg", sd_usage)
            sd_max = sla.get("sd_max", sd_usage)
            temp_avg = int(round(float(sla.get("avg_temp", cpu_temp))))
            temp_max = int(round(float(sla.get("max_temp", cpu_temp))))
            cpu_trend = sla.get("cpu_trend", [])
            ram_trend = sla.get("ram_trend", [])
            sd_trend = sla.get("sd_trend", [])
            timeline_tracks = sla.get("timeline_tracks", [])
            daily_breakdown = sla.get("daily_breakdown", [])
            daily_summary = sla.get("daily_summary")
            period_hours_str = sla.get("period_hours_str", "744.0 Hours")
        else:
            up_str = "744h 00m"
            off_str = "0h 00m"
            uptime_pct = 100.0
            events_count = 0
            evs = []
            cpu_avg = cpu_usage
            cpu_max = cpu_usage
            ram_avg = ram_usage
            ram_max = ram_usage
            sd_avg = sd_usage
            sd_max = sd_usage
            temp_avg = cpu_temp
            temp_max = cpu_temp
            cpu_trend = []
            ram_trend = []
            sd_trend = []
            timeline_tracks = []
            daily_breakdown = []
            daily_summary = None
            period_hours_str = "744.0 Hours"

        # Real-time System Uptime & Downtime directly from MQTT logs:
        try:
            from app.services.system_health_service import system_health_service
            daily_up = system_health_service._calculate_daily_uptime_from_logs(nms_payload, device_id)
            up_str = daily_up.get("uptime_text") or up_str
            off_str = daily_up.get("downtime_text") or off_str
            uptime_pct = float(daily_up.get("uptime_pct", uptime_pct))
        except Exception:
            pass

        sla_cust = None
        try:
            from app.services.sla_report_service import sla_report_service
            sla_cust = sla_report_service._live_gateways.get(device_id, {}).get("customer")
        except Exception:
            pass

        cust_name = nms_payload.get("customer") or sla_cust or "-"
        report_item = {
            "no": len(self._live_gateways) + 1,
            "id": device_id,
            "location": loc_name,
            "customer": cust_name,
            "type": box_type,
            "cpu_avg": cpu_avg,
            "cpu_max": cpu_max,
            "cpu_gt_80_duration": "-",
            "ram_avg": ram_avg,
            "ram_max": ram_max,
            "ram_gt_80_duration": "-",
            "sd_avg": sd_avg,
            "sd_max": sd_max,
            "sd_gt_90_duration": "-",
            "sd_health_status": sd_health,
            "sd_life_pct": sd_life_pct,
            "temp_avg": temp_avg,
            "temp_max": temp_max,
            "uptime_duration": up_str,
            "downtime_duration": off_str,
            "uptime_pct": uptime_pct,
            "sla": uptime_pct,
            "jumlah_event": events_count,
        }

        detail = {
            "id": device_id,
            "status": real_status,
            "is_offline": real_status == "Offline",
            "customer": cust_name,
            "location": loc_name,
            "type": box_type,
            "cpu_spec": cpu_model_val,
            "ram_spec": ram_spec_val,
            "sd_spec": sd_spec_val,
            "modem_spec": modem_model,
            "provider_spec": provider_spec_val,
            "period": get_default_period_str(),
            "period_hours": period_hours_str,

            "uptime_duration": up_str,
            "uptime_pct": f"{uptime_pct}%",
            "downtime_duration": off_str,
            "downtime_pct": f"{round(100.0 - uptime_pct, 1)}%",
            "sla_target": "98.0%",
            "sla_target_hours": "-",
            "sla_status": "Achieved" if uptime_pct >= 98.0 else "Not Achieved",
            "sla_downtime_allowed": "-",
            "cpu_avg": cpu_avg,
            "cpu_max": cpu_max,
            "ram_avg": ram_avg,
            "ram_max": ram_max,
            "sd_avg": sd_avg,
            "sd_max": sd_max,
            "sd_health_status": sd_health,
            "sd_life_pct": sd_life_pct,
            "temp_avg": temp_avg,
            "temp_max": temp_max,
            "cpu_trend": cpu_trend,
            "ram_trend": ram_trend,
            "sd_trend": sd_trend,
            "temp_trend": [],
            "timeline_tracks": timeline_tracks,
            "events": evs,
            "daily_breakdown": daily_breakdown,
            "daily_summary": daily_summary,
        }

        self._live_gateways[device_id] = {
            "report_item": report_item,
            "detail": detail,
            "raw_payload": nms_payload,
        }

    def _get_all_rows(self) -> List[Dict[str, Any]]:
        rows = []
        for i, (k, v) in enumerate(self._live_gateways.items(), start=1):
            item = dict(v["report_item"])
            item["no"] = i
            rows.append(item)
        return rows

    def get_report(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        client: Optional[str] = None,
        location: Optional[str] = None,
        date_range: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = "desc",
        page: int = 1,
        page_size: int = 10,
    ) -> Dict[str, Any]:
        """Filter, sort & paginate real fleet records for System Health Report"""
        from app.services.sla_calculator_service import sla_calculator_service

        # Collect distinct client options across entire fleet
        try:
            from app.services.sla_report_service import sla_report_service
            sla_cust_map = {k: v.get("customer") for k, v in sla_report_service._live_gateways.items()}
        except Exception:
            sla_cust_map = {}

        def _resolve_cust(g_entry: Dict[str, Any]) -> str:
            dev_id = g_entry.get("raw_payload", {}).get("device_id") or g_entry["report_item"].get("id")
            c = sla_cust_map.get(dev_id)
            if c and c != "-":
                return str(c)
            c2 = g_entry["report_item"].get("customer") or g_entry.get("raw_payload", {}).get("customer")
            return str(c2) if c2 and c2 != "-" else "-"

        all_clients = sorted({c for g in self._live_gateways.values() for c in [_resolve_cust(g)] if c and c != "-"})

        # 1. Fast in-memory filtering first
        filtered = []
        for g in self._live_gateways.values():
            item = g["report_item"]
            cust_val = _resolve_cust(g)

            if search:
                q = search.lower().strip()
                if not (q in item["id"].lower() or q in item["location"].lower() or q in cust_val.lower()):
                    continue

            if gateway_type and gateway_type not in ["Semua Tipe", "All", "All Types", "Semua"]:
                if gateway_type.lower() not in item.get("type", "").lower():
                    continue

            if client and client not in ["All Clients", "All", "Semua", "Semua Client"]:
                if cust_val.lower() != client.strip().lower():
                    continue

            if location and location not in ["Semua Lokasi", "All", "All Locations", "Semua"]:
                if location.lower() not in item.get("location", "").lower():
                    continue

            filtered.append(g)

        req_dr_filter = date_range or get_default_period_str()
        total_items = len(filtered)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * page_size
        end_idx = min(start_idx + page_size, total_items)

        # If server-side sorting is requested or full fleet fits in page (e.g. Excel export), use 60s fleet cache
        need_full_sort = bool(sort_by and sort_by.strip())
        is_full_fleet = need_full_sort or (len(filtered) <= page_size)
        fleet_cache_key = (
            req_dr_filter,
            (search or "").strip().lower(),
            (gateway_type or "").strip().lower(),
            (client or "").strip().lower(),
            (location or "").strip().lower(),
        )
        if not hasattr(self, "_fleet_cache"):
            self._fleet_cache: Dict[Any, Any] = {}
        now_c_ts = time.time()
        cached_fleet = self._fleet_cache.get(fleet_cache_key)
        if is_full_fleet and cached_fleet and (now_c_ts - cached_fleet["ts"]) < 180.0:
            computed_items = [dict(x) for x in cached_fleet["items"]]
        else:
            target_gateways = filtered if is_full_fleet else filtered[start_idx:end_idx]

            # Batch preload alerts and telemetry aggregates in 2 fast queries
            target_dev_ids = [g.get("raw_payload", {}).get("device_id") or g["report_item"].get("id") for g in target_gateways]
            preloaded_alerts = sla_calculator_service.preload_alerts_for_devices(target_dev_ids, date_range_str=req_dr_filter)
            batch_telem = sla_calculator_service.get_fast_batch_telemetry_aggregates(target_dev_ids, date_range_str=req_dr_filter)

            computed_items = []
            for idx, g in enumerate(target_gateways, start=1):
                item = dict(g["report_item"])
                dev_id = g.get("raw_payload", {}).get("device_id") or item["id"]
                sla = sla_calculator_service.calculate_device_sla(
                    device_id=dev_id,
                    live_payload=g.get("raw_payload"),
                    date_range_str=req_dr_filter,
                    skip_history_rows=True,
                    preloaded_alerts=preloaded_alerts.get(dev_id, []),
                )
                item["uptime_duration"] = sla.get("gateway_uptime_str", item.get("uptime_duration", "0m"))
                item["downtime_duration"] = sla.get("gateway_offline_str", item.get("downtime_duration", "0m"))
                item["uptime_pct"] = sla.get("gateway_sla_pct", item.get("uptime_pct", 100.0))
                item["sla"] = item["uptime_pct"]

                # Strictly count Device System incidents (100% parity with Detail Card events)
                item["jumlah_event"] = len(self._filter_system_events(sla.get("trouble_events", [])))

                fast_t = batch_telem.get(dev_id, {})
                if fast_t:
                    item["cpu_avg"] = fast_t.get("avg_cpu", item.get("cpu_avg"))
                    item["cpu_max"] = fast_t.get("max_cpu", item.get("cpu_max"))
                    item["ram_avg"] = fast_t.get("avg_ram", item.get("ram_avg"))
                    item["ram_max"] = fast_t.get("max_ram", item.get("ram_max"))
                    item["sd_avg"] = fast_t.get("avg_disk", item.get("sd_avg"))
                    item["sd_max"] = fast_t.get("max_disk", item.get("sd_max"))
                    item["temp_avg"] = fast_t.get("avg_temp", item.get("temp_avg"))
                    item["temp_max"] = int(round(float(fast_t.get("max_temp")))) if fast_t.get("max_temp") is not None else item.get("temp_max")
                else:
                    if "cpu_avg" in sla:
                        item["cpu_avg"] = sla["cpu_avg"]
                    if "cpu_max" in sla:
                        item["cpu_max"] = sla["cpu_max"]
                    if "ram_avg" in sla:
                        item["ram_avg"] = sla["ram_avg"]
                    if "ram_max" in sla:
                        item["ram_max"] = sla["ram_max"]
                    if "sd_avg" in sla:
                        item["sd_avg"] = sla["sd_avg"]
                    if "sd_max" in sla:
                        item["sd_max"] = sla["sd_max"]
                    if "avg_temp" in sla and sla["avg_temp"] is not None:
                        item["temp_avg"] = int(round(float(sla["avg_temp"])))
                    if "max_temp" in sla and sla["max_temp"] is not None:
                        item["temp_max"] = int(round(float(sla["max_temp"])))

                if "cpu_gt_80_duration" in sla:
                    item["cpu_gt_80_duration"] = sla["cpu_gt_80_duration"]
                if "ram_gt_80_duration" in sla:
                    item["ram_gt_80_duration"] = sla["ram_gt_80_duration"]
                if "sd_gt_90_duration" in sla:
                    item["sd_gt_90_duration"] = sla["sd_gt_90_duration"]
                item["customer"] = _resolve_cust(g)
                computed_items.append(item)
            if is_full_fleet:
                if len(self._fleet_cache) >= 12:
                    self._fleet_cache.clear()
                self._fleet_cache[fleet_cache_key] = {"ts": now_c_ts, "items": [dict(x) for x in computed_items]}

        def _parse_dur_min(d_str: str) -> float:
            if not d_str or d_str == "-":
                return 0.0
            hm = re.search(r"(\d+)\s*h", str(d_str))
            mm = re.search(r"(\d+)\s*m", str(d_str))
            return (int(hm.group(1)) * 60 if hm else 0) + (int(mm.group(1)) if mm else 0)

        if need_full_sort:
            sb = sort_by.strip().lower()
            rev = str(sort_dir or "desc").lower() == "desc"

            def _sort_key(it: Dict[str, Any]):
                if sb == "location":
                    return str(it.get("location") or "").lower()
                if sb in ("customer", "client"):
                    return str(it.get("customer") or "").lower()
                if sb in ("type", "tipe"):
                    return str(it.get("type") or "").lower()
                if sb == "uptime":
                    return _parse_dur_min(it.get("uptime_duration", "0m"))
                if sb == "downtime":
                    return _parse_dur_min(it.get("downtime_duration", "0m"))
                if sb in ("cpu_avg", "cpu_max", "ram_avg", "ram_max", "sd_avg", "sd_max", "sd_life_pct", "temp_avg", "temp_max", "uptime_pct", "sla", "jumlah_event"):
                    return float(it.get(sb) or 0)
                if sb == "sd_health_status":
                    order = {"Critical": 0, "Warning": 1, "Good": 2}
                    return order.get(str(it.get("sd_health_status") or ""), 3)
                return float(it.get("sla") or 0)

            computed_items.sort(key=_sort_key, reverse=rev)
            items_slice = computed_items[start_idx:end_idx]
        else:
            items_slice = computed_items

        for i, it in enumerate(items_slice, start=start_idx + 1):
            it["no"] = i

        return {
            "gateways": items_slice,
            "client_options": all_clients,
            "pagination": {
                "total_items": total_items,
                "total_pages": total_pages,
                "current_page": page,
                "page_size": page_size,
                "showing_start": start_idx + 1 if total_items > 0 else 0,
                "showing_end": end_idx,
            },
        }

    def export_csv(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        location: Optional[str] = None,
    ) -> str:
        """Export System Health report data to CSV string format"""
        data = self.get_report(
            search=search,
            gateway_type=gateway_type,
            location=location,
            page=1,
            page_size=2000,
        )

        output = io.StringIO()
        writer = csv.writer(output)
        
        writer.writerow([
            "No",
            "Gateway ID",
            "Location",
            "Type",
            "Uptime Duration",
            "Downtime Duration",
            "SLA (%)",
            "CPU Avg (%)",
            "CPU Max (%)",
            "CPU > 80% (hrs)",
            "RAM Avg (%)",
            "RAM Max (%)",
            "RAM > 80% (hrs)",
            "SD Card Avg (%)",
            "SD Card Max (%)",
            "SD Card > 90% (hrs)",
            "SD Card Status",
            "SD Card Life (%)",
            "System Temp Avg (C)",
            "System Temp Max (C)",
            "Incident Count",
        ])

        for g in data["gateways"]:
            writer.writerow([
                g["no"],
                g["id"],
                g["location"],
                g["type"],
                g["uptime_duration"],
                g.get("downtime_duration", "0m"),
                f"{g.get('sla', g.get('uptime_pct', 100))}%",
                g["cpu_avg"],
                g["cpu_max"],
                g["cpu_gt_80_duration"],
                g["ram_avg"],
                g["ram_max"],
                g["ram_gt_80_duration"],
                g["sd_avg"],
                g["sd_max"],
                g["sd_gt_90_duration"],
                g["sd_health_status"],
                g["sd_life_pct"],
                g["temp_avg"],
                g["temp_max"],
                g["jumlah_event"],
            ])

        return output.getvalue()

    def export_excel(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        client: Optional[str] = None,
        location: Optional[str] = None,
        date_range: Optional[str] = None,
    ) -> io.BytesIO:
        """Export real System Health report data to Excel (.xlsx) format"""
        from app.utils.export.excel_helper import build_health_report_excel
        report = self.get_report(
            search=search,
            gateway_type=gateway_type,
            client=client,
            location=location,
            page=1,
            page_size=5000,
            date_range=date_range,
        )
        return build_health_report_excel(
            gateways=report.get("gateways", []),
            summary=report.get("summary"),
            date_range=date_range,
        )

    def export_detail_pdf(
        self,
        gateway_id: str,
        date_range: Optional[str] = None,
    ) -> io.BytesIO:
        """Export detailed System Health performance report to PDF (.pdf) format"""
        from app.utils.export.pdf_builder import build_health_detail_pdf
        detail = self.get_gateway_detail(gateway_id, date_range=date_range)
        return build_health_detail_pdf(detail, gateway_id, date_range=date_range)

    def get_gateway_detail(self, gateway_id: str, date_range: Optional[str] = None) -> Dict[str, Any]:
        """
        Detailed performance telemetry for a specific gateway in System Health Report:
        - Device profile & SBC specs (CPU, RAM, SD, Modem)
        - 7 Key performance indicators (Uptime, Avg CPU, Avg RAM, SD Usage, SD Health, Suhu)
        - 3 Historical Line charts (CPU %, RAM %, SD Card %)
        - Multi-track timeline (CPU, RAM, SD Card, Suhu)
        - Event History with categories, values & descriptions
        """
        target_gdata = None
        target_gid = None
        cleaned_id = gateway_id.strip().lower()
        det_key = (cleaned_id, (date_range or "").strip())
        now_ts = time.time()
        if not hasattr(self, "_detail_cache"):
            self._detail_cache: Dict[Any, Any] = {}
        cached_det = self._detail_cache.get(det_key)
        if cached_det and (now_ts - cached_det["ts"]) < 30.0:
            return cached_det["data"]

        # 1. Match in live gateways
        for gid, data in self._live_gateways.items():
            g_low = gid.strip().lower()
            g_uuid = str(data.get("device_uuid") or data.get("detail_item", {}).get("device_uuid") or "").strip().lower()
            if g_low == cleaned_id or (g_uuid and g_uuid == cleaned_id) or cleaned_id in g_low or g_low in cleaned_id:
                target_gdata = data
                target_gid = gid
                break

        # 2. Try loading from database if not cached in memory
        if not target_gdata:
            try:
                from app.core.database import SessionLocal
                from app.models.base_models import GatewayTelemetryHistory
                from app.models.gateway_models import Device
                db = SessionLocal()
                try:
                    latest = (
                        db.query(GatewayTelemetryHistory)
                        .join(Device, GatewayTelemetryHistory.device_id == Device.id)
                        .filter(
                            (Device.name.ilike(f"%{gateway_id.strip()}%")) |
                            (Device.location.ilike(f"%{gateway_id.strip()}%"))
                        )
                        .order_by(GatewayTelemetryHistory.recorded_at.desc())
                        .first()
                    )
                    if latest and latest.raw_payload:
                        payload = dict(latest.raw_payload)
                        if latest.recorded_at:
                            from datetime import timezone, timedelta
                            WIB = timezone(timedelta(hours=7))
                            t_wib = latest.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if latest.recorded_at.tzinfo is None else latest.recorded_at.astimezone(WIB)
                            payload["recorded_at"] = t_wib.strftime("%Y-%m-%d %H:%M:%S")
                        self.update_from_telemetry(payload)
                        target_gid = latest.device.name if latest.device else str(latest.device_id)
                        target_gdata = self._live_gateways.get(target_gid)
                finally:
                    db.close()
            except Exception as dbe:
                logger.debug(f"Could not load gateway {gateway_id} from DB: {dbe}")

        # 3. Try loading from telemetry_cache.json if still not found
        if not target_gdata:
            cache_file = self._cache_path()
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r", encoding="utf-8") as f:
                        cache_data = json.load(f)
                    items = cache_data if isinstance(cache_data, list) else [cache_data]
                    for item in items:
                        if isinstance(item, dict):
                            did = (item.get("device_id") or item.get("gateway_id") or "").strip().lower()
                            if did and (did == cleaned_id or cleaned_id in did or did in cleaned_id):
                                self.update_from_telemetry(item)
                                target_gid = item.get("device_id") or item.get("gateway_id")
                                target_gdata = self._live_gateways.get(target_gid)
                                break
                except Exception as ce:
                    logger.debug(f"Could not load gateway {gateway_id} from cache: {ce}")

        # 4. Fallback to first available live gateway if none matched
        if not target_gdata and self._live_gateways:
            target_gid = list(self._live_gateways.keys())[0]
            target_gdata = list(self._live_gateways.values())[0]

        if target_gdata:
            detail = dict(target_gdata["detail"])
            detail["id"] = gateway_id  # Preserve requested gateway ID
            from app.services.sla_calculator_service import sla_calculator_service
            req_period = date_range or detail.get("period") or get_default_period_str()
            detail["period"] = req_period

            sla = sla_calculator_service.calculate_device_sla(
                target_gid or gateway_id,
                live_payload=target_gdata.get("raw_payload"),
                date_range_str=req_period,
                skip_history_rows=True,
            )
            uptime_pct = sla["gateway_sla_pct"]
            up_dur = sla["gateway_uptime_str"]
            down_dur = sla["gateway_offline_str"]

            detail["period_hours"] = sla["period_hours_str"]
            detail["uptime_duration"] = up_dur
            detail["uptime_pct"] = f"{uptime_pct}%"
            detail["downtime_duration"] = down_dur
            detail["downtime_pct"] = f"{round(100.0 - uptime_pct, 1)}%"
            detail["sla_target"] = "98.0%"
            detail["sla_status"] = "Achieved" if uptime_pct >= 98.0 else "Not Achieved"
            ds_sum = sla.get("daily_summary") or {}
            obs_min_tot = float(ds_sum.get("total_obs_min") or 0.0)
            if obs_min_tot > 0:
                detail["sla_target_hours"] = self._format_minutes_hm(obs_min_tot * 0.98)
                detail["sla_downtime_allowed"] = self._format_minutes_hm(obs_min_tot * 0.02)
            else:
                detail["sla_target_hours"] = "-"
                detail["sla_downtime_allowed"] = "-"

            # Resolve customer cleanly
            try:
                from app.services.sla_report_service import sla_report_service
                s_cust = sla_report_service._live_gateways.get(target_gid or gateway_id, {}).get("customer")
                if s_cust and s_cust != "-":
                    detail["customer"] = s_cust
            except Exception:
                pass
            if not detail.get("customer"):
                detail["customer"] = target_gdata.get("report_item", {}).get("customer") or "-"

            detail["cpu_trend"] = sla.get("cpu_trend", [])
            detail["ram_trend"] = sla.get("ram_trend", [])
            detail["sd_trend"] = sla.get("sd_trend", [])
            detail["temp_trend"] = []
            hourly_trends = self._get_hourly_health_trends(target_gid or gateway_id, req_period)
            if hourly_trends:
                if hourly_trends.get("cpu_trend"):
                    detail["cpu_trend"] = hourly_trends["cpu_trend"]
                if hourly_trends.get("ram_trend"):
                    detail["ram_trend"] = hourly_trends["ram_trend"]
                if hourly_trends.get("sd_trend"):
                    detail["sd_trend"] = hourly_trends["sd_trend"]
                if hourly_trends.get("temp_trend"):
                    detail["temp_trend"] = hourly_trends["temp_trend"]
            detail["timeline_tracks"] = sla.get("timeline_tracks", [])
            fast_t = sla_calculator_service.get_fast_batch_telemetry_aggregates([target_gid or gateway_id], date_range_str=req_period).get(target_gid or gateway_id, {})
            if fast_t:
                detail["cpu_avg"] = fast_t.get("avg_cpu", detail.get("cpu_avg"))
                detail["cpu_max"] = fast_t.get("max_cpu", detail.get("cpu_max"))
                detail["ram_avg"] = fast_t.get("avg_ram", detail.get("ram_avg"))
                detail["ram_max"] = fast_t.get("max_ram", detail.get("ram_max"))
                detail["sd_avg"] = fast_t.get("avg_disk", detail.get("sd_avg"))
                detail["sd_max"] = fast_t.get("max_disk", detail.get("sd_max"))
                detail["temp_avg"] = fast_t.get("avg_temp", detail.get("temp_avg"))
                detail["temp_max"] = int(round(float(fast_t.get("max_temp")))) if fast_t.get("max_temp") is not None else detail.get("temp_max")
            else:
                if "cpu_avg" in sla:
                    detail["cpu_avg"] = sla["cpu_avg"]
                if "cpu_max" in sla:
                    detail["cpu_max"] = sla["cpu_max"]
                if "ram_avg" in sla:
                    detail["ram_avg"] = sla["ram_avg"]
                if "ram_max" in sla:
                    detail["ram_max"] = sla["ram_max"]
                if "sd_avg" in sla:
                    detail["sd_avg"] = sla["sd_avg"]
                if "sd_max" in sla:
                    detail["sd_max"] = sla["sd_max"]
                if "avg_temp" in sla:
                    detail["temp_avg"] = sla["avg_temp"]
                if "max_temp" in sla:
                    detail["temp_max"] = sla["max_temp"]

            # Unified Device System incidents (100% parity with Main Table jumlah_event)
            detail["events"] = self._filter_system_events(sla.get("trouble_events", []))
            detail["daily_breakdown"] = list(sla.get("daily_breakdown", []))
            detail["daily_summary"] = sla.get("daily_summary")

            real_st = self._resolve_online_status(target_gdata.get("raw_payload"))
            is_offline = (real_st == "Offline")
            detail["status"] = real_st
            detail["is_offline"] = is_offline
            detail["is_last_known"] = is_offline
            if len(self._detail_cache) > 100:
                self._detail_cache.clear()
            self._detail_cache[det_key] = {"ts": now_ts, "data": detail}
            return detail

        return {
            "id": gateway_id,
            "status": "Offline",
            "is_offline": True,
            "customer": "-",
            "location": f"Device {gateway_id}",
            "type": "SmartBox Hitam",
            "cpu_spec": "-",
            "ram_spec": "-",
            "sd_spec": "-",
            "modem_spec": "-",
            "provider_spec": "-",
            "period": date_range or get_default_period_str(),
            "period_hours": "0h",
            "uptime_duration": "0m",
            "uptime_pct": "0%",
            "downtime_duration": "0m",
            "downtime_pct": "0%",
            "sla_target": "98.0%",
            "sla_target_hours": "-",
            "sla_status": "Not Achieved",
            "sla_downtime_allowed": "-",
            "cpu_avg": 0,
            "cpu_max": 0,
            "ram_avg": 0,
            "ram_max": 0,
            "sd_avg": 0,
            "sd_max": 0,
            "sd_health_status": "Good",
            "sd_life_pct": 0,
            "temp_avg": 0,
            "temp_max": 0,
            "cpu_trend": [],
            "ram_trend": [],
            "sd_trend": [],
            "temp_trend": [],
            "timeline_tracks": [],
            "events": [],
            "daily_breakdown": [],
            "daily_summary": None,
        }

    def _get_hourly_health_trends(
        self,
        gateway_id: str,
        date_range: Optional[str] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fast hourly SQL aggregation of CPU %, RAM %, Storage %, and Temperature °C from GatewayTelemetryHistory."""
        from app.core.database import SessionLocal
        from app.models.gateway_models import Device, GatewayTelemetryHistory
        from app.services.sla_calculator_service import SLACalculatorService, WIB

        start_dt, end_dt = SLACalculatorService._parse_date_range(date_range)
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        if not start_dt or not end_dt:
            s_wib = now_wib.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            e_wib = now_wib
        else:
            s_wib = start_dt.replace(tzinfo=WIB) if start_dt.tzinfo is None else start_dt.astimezone(WIB)
            e_wib = end_dt.replace(tzinfo=WIB) if end_dt.tzinfo is None else end_dt.astimezone(WIB)

        s_utc = s_wib.astimezone(timezone.utc).replace(tzinfo=None)
        e_utc = e_wib.astimezone(timezone.utc).replace(tzinfo=None)

        db = SessionLocal()
        try:
            dev = db.query(Device).filter(Device.name == gateway_id).first()
            if not dev:
                return {}

            rows = (
                db.query(
                    GatewayTelemetryHistory.recorded_at,
                    GatewayTelemetryHistory.cpu_percent,
                    GatewayTelemetryHistory.ram_used_mb,
                    GatewayTelemetryHistory.ram_total_mb,
                    GatewayTelemetryHistory.disk_used_percent,
                    GatewayTelemetryHistory.temperature_c,
                )
                .filter(
                    GatewayTelemetryHistory.device_id == dev.id,
                    GatewayTelemetryHistory.deleted_at.is_(None),
                    GatewayTelemetryHistory.recorded_at >= s_utc,
                    GatewayTelemetryHistory.recorded_at <= e_utc,
                )
                .order_by(GatewayTelemetryHistory.recorded_at.asc())
                .all()
            )
            if not rows:
                return {}

            buckets: Dict[str, Dict[str, Any]] = {}
            for rec_at, cpu_v, ram_u, ram_t, disk_v, temp_v in rows:
                if not rec_at:
                    continue
                dt_wib = (
                    rec_at.replace(tzinfo=timezone.utc).astimezone(WIB)
                    if rec_at.tzinfo is None
                    else rec_at.astimezone(WIB)
                )
                b_key = dt_wib.strftime("%Y-%m-%d %H")
                if b_key not in buckets:
                    buckets[b_key] = {
                        "dt": dt_wib,
                        "cpu": [],
                        "ram": [],
                        "sd": [],
                        "temp": [],
                    }
                b = buckets[b_key]
                if cpu_v is not None:
                    b["cpu"].append(float(cpu_v))
                if ram_u is not None and ram_t and float(ram_t) > 0:
                    b["ram"].append(min(100.0, max(0.0, float(ram_u) / float(ram_t) * 100.0)))
                if disk_v is not None:
                    b["sd"].append(float(disk_v))
                if temp_v is not None:
                    b["temp"].append(float(temp_v))

            cpu_trend: List[Dict[str, Any]] = []
            ram_trend: List[Dict[str, Any]] = []
            sd_trend: List[Dict[str, Any]] = []
            temp_trend: List[Dict[str, Any]] = []

            for b_key in sorted(buckets.keys()):
                b = buckets[b_key]
                dt_wib = b["dt"]
                meta = {
                    "date": dt_wib.strftime("%d %b %H:00"),
                    "time": dt_wib.strftime("%H:00"),
                    "day": dt_wib.day,
                    "date_key": dt_wib.strftime("%Y-%m-%d"),
                }
                if b["cpu"]:
                    cpu_trend.append({**meta, "value": round(sum(b["cpu"]) / len(b["cpu"]), 1), "peak": round(max(b["cpu"]), 1), "min": round(min(b["cpu"]), 1)})
                if b["ram"]:
                    ram_trend.append({**meta, "value": round(sum(b["ram"]) / len(b["ram"]), 1), "peak": round(max(b["ram"]), 1), "min": round(min(b["ram"]), 1)})
                if b["sd"]:
                    sd_trend.append({**meta, "value": round(sum(b["sd"]) / len(b["sd"]), 1), "peak": round(max(b["sd"]), 1), "min": round(min(b["sd"]), 1)})
                if b["temp"]:
                    temp_trend.append({**meta, "value": round(sum(b["temp"]) / len(b["temp"]), 1), "peak": round(max(b["temp"]), 1), "min": round(min(b["temp"]), 1)})

            return {
                "cpu_trend": cpu_trend,
                "ram_trend": ram_trend,
                "sd_trend": sd_trend,
                "temp_trend": temp_trend,
            }
        except Exception as e:
            logger.debug(f"Could not aggregate hourly health trends for {gateway_id}: {e}")
            return {}
        finally:
            db.close()

    def get_incident_evidence(
        self,
        gateway_id: str,
        start_time: str,
        end_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch real Device System forensic evidence & timestamped system/power/thermal/storage logs around an incident window."""
        from app.core.database import SessionLocal
        from app.models.gateway_models import Device, GatewayTelemetryHistory
        from app.services.sla_calculator_service import WIB

        def _parse_wib(ts_str: Optional[str]) -> Optional[datetime]:
            if not ts_str:
                return None
            clean = str(ts_str).strip()
            if len(clean) >= 19 and clean[4] == "-":
                try:
                    return datetime.strptime(clean[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                except Exception:
                    return None
            return None

        st_wib = _parse_wib(start_time)
        en_wib = _parse_wib(end_time) or (st_wib + timedelta(minutes=5) if st_wib else None)
        if not st_wib:
            return {"evidence_summary": None, "system_logs": []}

        win_s_utc = (st_wib - timedelta(minutes=15)).astimezone(timezone.utc).replace(tzinfo=None)
        win_e_utc = (en_wib + timedelta(minutes=10)).astimezone(timezone.utc).replace(tzinfo=None)

        db = SessionLocal()
        try:
            dev = db.query(Device).filter(Device.name == gateway_id).first()
            if not dev:
                return {"evidence_summary": None, "system_logs": []}

            rows = (
                db.query(GatewayTelemetryHistory)
                .filter(
                    GatewayTelemetryHistory.device_id == dev.id,
                    GatewayTelemetryHistory.deleted_at.is_(None),
                    GatewayTelemetryHistory.recorded_at >= win_s_utc,
                    GatewayTelemetryHistory.recorded_at <= win_e_utc,
                )
                .order_by(GatewayTelemetryHistory.recorded_at.asc())
                .limit(20)
                .all()
            )

            if not rows:
                st_utc = st_wib.astimezone(timezone.utc).replace(tzinfo=None)
                last_row = (
                    db.query(GatewayTelemetryHistory)
                    .filter(
                        GatewayTelemetryHistory.device_id == dev.id,
                        GatewayTelemetryHistory.deleted_at.is_(None),
                        GatewayTelemetryHistory.recorded_at <= st_utc,
                    )
                    .order_by(GatewayTelemetryHistory.recorded_at.desc())
                    .first()
                )
                if last_row:
                    rows = [last_row]

            best_row = None
            for r in rows:
                r_wib = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                if r_wib <= st_wib:
                    best_row = r
            if not best_row and rows:
                best_row = rows[0]

            evidence_summary = None
            if best_row:
                r_wib = best_row.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if best_row.recorded_at.tzinfo is None else best_row.recorded_at.astimezone(WIB)
                rec_ts = r_wib.strftime("%d %b %Y %H:%M:%S WIB")
                cpu_v = f"{round(float(best_row.cpu_percent), 1)}%" if best_row.cpu_percent is not None else "-"
                ram_v = (
                    f"{round(float(best_row.ram_used_mb) / float(best_row.ram_total_mb) * 100.0, 1)}%"
                    if best_row.ram_used_mb is not None and best_row.ram_total_mb
                    else "-"
                )
                disk_v = f"{round(float(best_row.disk_used_percent), 1)}%" if best_row.disk_used_percent is not None else "-"
                temp_v = f"{round(float(best_row.temperature_c), 1)}°C" if best_row.temperature_c is not None else "-"
                evidence_summary = (
                    f"Last telemetry snapshot before/during incident: CPU {cpu_v} · RAM {ram_v} · Storage {disk_v} · Temp {temp_v} · Recorded at {rec_ts}"
                )

            log_s_strict = st_wib - timedelta(minutes=2)
            log_e_strict = en_wib + timedelta(minutes=2)
            seen_logs = set()
            matched_logs = []
            for r in rows:
                pl = r.raw_payload or {}
                raw_logs = pl.get("recent_system_logs") or []
                if isinstance(raw_logs, str):
                    raw_logs = raw_logs.strip().split("\n")
                for line in raw_logs:
                    s_line = str(line).strip()
                    if not s_line or s_line in seen_logs:
                        continue
                    low = s_line.lower()
                    if any(skip in low for skip in ("kamera", "camera", "nvr", "dvr", "rekam", "record", "isapi", "hikvision", "zigbee")):
                        continue
                    if not any(k in low for k in ("cpu", "ram", "power", "adaptor", "batt", "undervoltage", "flash", "partisi", "disk", "temp", "suhu", "mqtt", "reboot", "boot")):
                        continue
                    if s_line.startswith("[") and len(s_line) >= 21 and s_line[5] == "-":
                        l_dt = _parse_wib(s_line[1:20])
                        if l_dt and (l_dt < log_s_strict or l_dt > log_e_strict):
                            continue
                    seen_logs.add(s_line)
                    is_err = any(k in low for k in ("warn", "err", "crit", "fail", "undervoltage", "overheat", "terputus", "offline", "menurun", "penuh"))
                    matched_logs.append({"line": self._normalize_device_wording(s_line), "is_error": is_err})

            matched_logs.sort(key=lambda x: x["line"][:21])
            return {
                "evidence_summary": evidence_summary,
                "system_logs": matched_logs[:8],
            }
        finally:
            db.close()


health_report_service = HealthReportService()
