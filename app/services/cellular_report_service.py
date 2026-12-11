import os
import json
import time
import logging
import io
import csv
from typing import Dict, Any, List, Optional
from datetime import datetime
from app.services.sla_calculator_service import sla_calculator_service, get_default_period_str

logger = logging.getLogger("cellular-report-service")



class CellularReportService:
    """
    Service layer for Cellular Historical Telemetry Report:
    100% Real data from MQTT Telemetry & gateway persistence:
    Fleet SIM cards, CPU-Modem communication SLA, Network Connection uptime,
    RSRP/Temp analytics, and incident trouble events.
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
        logger.info(f"CellularReportService: Hydrated {len(self._live_gateways)} gateway(s)")

    def reload_telemetry_cache(self):
        """Flushes in-memory gateway states and reloads fresh telemetry from PostgreSQL."""
        self._live_gateways.clear()
        self._device_locations.clear()
        self._load_persisted_telemetry()
        logger.info(f"CellularReportService: Telemetry reloaded. Active live gateways: {len(self._live_gateways)}")

    def update_from_telemetry(self, nms_payload: Dict[str, Any], compute_sla: bool = True):
        """Ingests live MQTT telemetry and generates real performance/SLA metrics."""
        device_id = nms_payload.get("device_id")
        if not device_id:
            return
        dev_uuid = str(nms_payload.get("device_uuid", ""))
        inactives = getattr(self, "_inactive_gateways", None)
        if inactives and (device_id in inactives or (dev_uuid and dev_uuid in inactives)):
            return

        sim = nms_payload.get("cellular_sim", {})
        modem = nms_payload.get("modem_usb", {})
        gw_sys = nms_payload.get("gateway_system", {})
        cpu = gw_sys.get("cpu", {})
        hw = gw_sys.get("hardware", {})

        sim_inserted = sim.get("sim_inserted", False)
        modem_connected = modem.get("connected", True)
        operator = sim.get("operator", "N/A")
        csq = sim.get("signal", {}).get("csq", 0)

        if csq > 0:
            rsrp_val = -(113 - 2 * csq)
        else:
            rsrp_val = -115

        temp_c = int(round(cpu.get("temperature_c", 45)))
        # Actual real sensor temperature of modem/hardware
        modem_temp_val = modem.get("temperature_c") or sim.get("temperature_c") or nms_payload.get("connectivity", {}).get("temperature_celsius") or temp_c

        # Extract authentic sms_quota_history with quota_main_gb
        quota_hist = sim.get("sms_quota_history") or {}
        quota_gb = quota_hist.get("quota_main_gb")
        if quota_gb is not None:
            try:
                quota_gb = round(float(quota_gb), 2)
            except (ValueError, TypeError):
                quota_gb = None
        else:
            quota_gb = None

        quota_info = quota_hist.get("quota_info")
        if not quota_info:
            quota_info = f"Kuota Internet {quota_gb} GB" if quota_gb is not None else "-"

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
            or f"Gateway {device_id}"
        )
        if device_id and loc_name and not loc_name.startswith("Gateway "):
            self._device_locations[device_id] = loc_name

        sim_num = sim.get("msisdn") or sim.get("iccid") or "-"
        if sim_num == "N/A" or not sim_inserted:
            sim_num = "-"

        raw_modem_model = str(modem.get("model") or "").strip()
        if "tidak terdeteksi" in raw_modem_model.lower():
            modem_model = "Not Detected"
        elif raw_modem_model.upper() in ("", "N/A", "NONE", "-"):
            modem_model = "-"
        else:
            modem_model = raw_modem_model
        provider_label = operator if (operator != "N/A" and sim_inserted) else "No SIM"

        ts_str = nms_payload.get("datetime_utc7") or datetime.now().strftime("%Y-%m-%d %H:%M:%S (UTC+7 / WIB)")
        clean_update = ts_str.split(" (")[0] if " (" in ts_str else ts_str[:16]

        if compute_sla:
            sla = sla_calculator_service.calculate_device_sla(device_id, live_payload=nms_payload, exclude_device_offline=True)
            up_str = sla.get("cpu_modem_uptime_str", sla["gateway_uptime_str"])
            off_str = sla.get("cpu_modem_offline_str", sla["gateway_offline_str"])
            sr = sla.get("cpu_modem_success_rate", sla["gateway_sla_pct"])
            net_up_str = sla.get("network_uptime_str", sla["cellular_uptime_str"])
            net_off_str = sla.get("network_offline_str", sla["cellular_offline_str"])
            net_sr = sla.get("network_success_rate", sla["cellular_sla_pct"])
            cell_events = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_modem", "cellular"] or ev.get("category") in ["CPU - Modem", "Seluler / Network"]]
            events_count = len(cell_events)
            raw_ping = nms_payload.get("cellular_sim", {}).get("data_traffic", {}).get("ping_ms")
            sla_ping = sla.get("avg_ping")
            if sla_ping is not None:
                resp_ms = sla_ping
            elif raw_ping is not None and sim_inserted:
                try:
                    resp_ms = round(float(raw_ping), 1)
                except (ValueError, TypeError):
                    resp_ms = None
            else:
                resp_ms = None
            resp_ms_str = f"{resp_ms} ms" if resp_ms is not None else "-"
            modem_temp_res = sla.get("avg_temp", int(round(modem_temp_val)))
            network_avg_rsrp = sla.get("avg_rsrp", rsrp_val)
            network_avg_temp = sla.get("avg_temp", temp_c)
            period_hours_str = sla["period_hours_str"]
            timeline_segments = sla["timeline_tracks"][0]["segments"] if sla.get("timeline_tracks") else []
            daily_breakdown = sla.get("daily_breakdown", [])
            daily_summary = sla.get("daily_summary")
            success_rate_checks = "Target: ≥ 98.0%"
            if sla.get("min_temp") is not None and sla.get("max_temp") is not None and sla["min_temp"] != sla["max_temp"]:
                temp_range = f"Min {sla['min_temp']}°C | Max {sla['max_temp']}°C"
            elif modem_temp_res is not None:
                temp_range = "High" if modem_temp_res >= 65 else ("Elevated" if modem_temp_res >= 50 else "Normal")
            else:
                temp_range = "-"
        else:
            up_str = "744h 00m"
            off_str = "0h 00m"
            sr = 100.0
            net_up_str = "744h 00m"
            net_off_str = "0h 00m"
            net_sr = 100.0
            cell_events = []
            events_count = 0
            resp_ms_str = "-"
            resp_ms = None
            modem_temp_res = int(round(modem_temp_val)) if modem_temp_val is not None else None
            network_avg_rsrp = rsrp_val
            network_avg_temp = temp_c
            period_hours_str = "744.0 Hours"
            timeline_segments = []
            daily_breakdown = []
            daily_summary = None
            success_rate_checks = "Target: ≥ 98.0%"
            temp_range = ("High" if modem_temp_res >= 65 else ("Elevated" if modem_temp_res >= 50 else "Normal")) if modem_temp_res is not None else "-"

        sla_cust = None
        try:
            from app.services.sla_report_service import sla_report_service
            sla_cust = sla_report_service._live_gateways.get(device_id, {}).get("customer")
        except Exception:
            pass

        report_item = {
            "no": len(self._live_gateways) + 1,
            "id": device_id,
            "location": loc_name,
            "type": box_type,
            "customer": nms_payload.get("customer") or sla_cust or "-",
            "modem": modem_model,
            "modem_name": modem_model,
            "modem_temp": modem_temp_res,
            "provider": provider_label,
            "sim_number": sim_num,
            "quota_remaining_gb": quota_gb,
            "cpu_modem_uptime": up_str,
            "cpu_modem_offline": off_str,
            "cpu_modem_success_rate": sr,
            "cpu_modem_avg_resp_ms": resp_ms,
            "network_uptime": net_up_str,
            "network_offline": net_off_str,
            "network_success_rate": net_sr,
            "network_avg_rsrp": network_avg_rsrp,
            "network_avg_temp": network_avg_temp,
            "sla": round((sr + net_sr) / 2.0, 1),
            "trouble_events_count": events_count,
            "trouble_last_offline": clean_update,
            "last_seen": clean_update,
        }

        formatted_trouble_events = []
        for idx, te in enumerate(cell_events, 1):
            formatted_trouble_events.append({
                "no": idx,
                "start_time": te.get("start_time", clean_update),
                "end_time": te.get("end_time", "Present"),
                "duration": te.get("duration", "15m"),
                "category": te.get("category", "Cellular Network"),
                "metric": te.get("metric") or ("cpu_modem" if "modem" in te.get("category", "").lower() else "cellular"),
                "title": te.get("title") or te.get("description", "Network Disruption"),
                "description": te.get("description") or te.get("title", "Network Disruption"),
                "cause": te.get("cause") or te.get("description") or "Network Disruption",
                "status": te.get("status", "Resolved"),
                "duration_minutes": te.get("duration_minutes"),
                "date_str": te.get("date_str"),
                "telemetry_history_id": te.get("telemetry_history_id"),
            })

        if not formatted_trouble_events:
            formatted_trouble_events.append({
                "no": 1,
                "start_time": clean_update,
                "end_time": "Present",
                "duration": "0m",
                "category": "Cellular",
                "description": "Normal Operation",
                "cause": "Normal Operation (No incidents detected)",
                "status": "Resolved",
            })

        active_period = get_default_period_str()

        detail_obj = {
            "id": device_id,
            "status": "Online" if sim_inserted else "Offline",
            "location": loc_name,
            "type": report_item["type"],
            "modem": modem_model,
            "provider": provider_label,
            "sim_number": sim_num,
            "sim_status": "Active" if sim_inserted else "Not Detected",
            "quota_main_gb": quota_gb,
            "quota_info": quota_info,
            "ip_address": (
                "-"
                if str(nms_payload.get("cellular_sim", {}).get("data_traffic", {}).get("cellular_ip") or "").strip().upper() in ("", "N/A", "NONE", "-")
                else str(nms_payload.get("cellular_sim", {}).get("data_traffic", {}).get("cellular_ip")).strip()
            ),
            "period": active_period,
            "period_hours": period_hours_str,

            "cpu_modem_uptime": up_str,
            "cpu_modem_uptime_pct": f"{sr}%",
            "cpu_modem_offline": off_str,
            "cpu_modem_offline_pct": f"{round(100.0 - sr, 1)}%",
            "success_rate": f"{sr}%",
            "success_rate_checks": success_rate_checks,
            "avg_response_time": resp_ms_str,
            "network_uptime": net_up_str,
            "network_uptime_pct": f"{net_sr}%",
            "network_offline": net_off_str,
            "network_offline_pct": f"{round(100.0 - net_sr, 1)}%",
            "avg_rsrp": f"{rsrp_val} dBm",
            "avg_modem_temp": f"{modem_temp_res}°C",
            "temp_range": temp_range,
            "total_gangguan": f"{events_count} events",
            "timeline_segments": timeline_segments,
            "trouble_events": formatted_trouble_events,
            "daily_breakdown": daily_breakdown,
            "daily_summary": daily_summary,
        }

        self._live_gateways[device_id] = {
            "table_item": report_item,
            "detail_item": detail_obj,
            "raw_payload": nms_payload,
        }

    @staticmethod
    def _normalize_provider(raw_val: Optional[str]) -> str:
        txt = str(raw_val or "").strip()
        if not txt or txt.upper() in ("-", "N/A", "NONE", "UNKNOWN"):
            return "-"
        low = txt.lower()
        if "no sim" in low or "not detected" in low:
            return "No SIM"
        if any(k in low for k in ("telkomsel", "tsel", "simpati", "kartu as", "halo", "51010", "by.u")):
            return "Telkomsel"
        if any(k in low for k in ("indosat", "im3", "ooredoo", "mentari", "tri", "hutchison", "51001", "51021", "51089")):
            return "Indosat"
        if any(k in low for k in ("xl", "axiata", "axis", "smartfren", "51011", "51008", "51009")):
            return "XL Axiata"
        return txt

    @staticmethod
    def _parse_duration_mins(dur_str: Optional[str]) -> float:
        """Convert duration string like '34h 59m', '45m', '2d 3h' into numeric minutes for sorting."""
        if not dur_str or str(dur_str).strip() in ("-", "N/A", "0m"):
            return 0.0
        import re
        s = str(dur_str).lower()
        total = 0.0
        for val, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", s):
            v = float(val)
            if unit == "d":
                total += v * 1440.0
            elif unit == "h":
                total += v * 60.0
            elif unit == "m":
                total += v
            elif unit == "s":
                total += v / 60.0
        return total

    def get_report(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        provider: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = "desc",
    ) -> Dict[str, Any]:
        """Filter & paginate 100% real fleet records for Cellular Report"""
        from app.services.sla_calculator_service import sla_calculator_service
        from app.services.sla_report_service import sla_report_service

        # Collect all available clients across the entire fleet (not just current page)
        all_clients_set = set()
        for g in self._live_gateways.values():
            dev_id = g.get("raw_payload", {}).get("device_id") or g["table_item"].get("id")
            c_val = (
                sla_report_service._live_gateways.get(dev_id, {}).get("customer")
                or g["table_item"].get("customer")
                or g.get("raw_payload", {}).get("customer")
            )
            if c_val and c_val != "-":
                all_clients_set.add(str(c_val).strip())
        client_options = sorted(all_clients_set)

        # 1. Fast in-memory filtering first
        filtered = []
        for g in self._live_gateways.values():
            item = g["table_item"]
            dev_id = g.get("raw_payload", {}).get("device_id") or item.get("id")
            eff_client = (
                sla_report_service._live_gateways.get(dev_id, {}).get("customer")
                or item.get("customer")
                or g.get("raw_payload", {}).get("customer")
                or "-"
            )
            norm_prov = self._normalize_provider(item.get("provider"))

            if search:
                q = search.lower().strip()
                if not (
                    q in item["id"].lower()
                    or q in item["location"].lower()
                    or q in item.get("sim_number", "").lower()
                    or q in norm_prov.lower()
                    or q in str(eff_client).lower()
                ):
                    continue

            if client and client not in ["All Clients", "Semua Client", "All", "Semua", "all"]:
                if str(eff_client).strip().lower() != client.strip().lower():
                    continue

            if gateway_type and gateway_type not in ["Semua Tipe", "All", "All Types", "Semua"]:
                if gateway_type.lower() not in item.get("type", "").lower():
                    continue

            if provider and provider not in ["Semua Provider", "All", "All Providers", "Semua"]:
                if provider.lower() not in norm_prov.lower():
                    continue

            if location and location not in ["Semua Lokasi", "All", "All Locations", "Semua"]:
                if location.lower() not in item.get("location", "").lower():
                    continue

            filtered.append(g)

        total_items = len(filtered)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * page_size
        end_idx = min(start_idx + page_size, total_items)

        req_dr = date_range or get_default_period_str()
        use_global_sort = bool(sort_by and str(sort_by).strip())
        is_full_fleet = use_global_sort or (len(filtered) <= page_size)
        fleet_cache_key = (
            req_dr,
            (search or "").strip().lower(),
            (gateway_type or "").strip().lower(),
            (provider or "").strip().lower(),
            (location or "").strip().lower(),
            (client or "").strip().lower(),
        )
        if not hasattr(self, "_fleet_cache"):
            self._fleet_cache: Dict[Any, Any] = {}
        now_c_ts = time.time()
        cached_fleet = self._fleet_cache.get(fleet_cache_key)
        if is_full_fleet and cached_fleet and (now_c_ts - cached_fleet["ts"]) < 180.0:
            items_computed = [dict(x) for x in cached_fleet["items"]]
        else:
            target_gateways = filtered if is_full_fleet else filtered[start_idx:end_idx]

            # 1. Batch preload alerts for target devices in ONE single SQL query
            page_dev_ids = [g.get("raw_payload", {}).get("device_id") or g["table_item"].get("id") for g in target_gateways]
            preloaded_alerts = sla_calculator_service.preload_alerts_for_devices(page_dev_ids, date_range_str=req_dr)

            # 2. Calculate authentic SLA for target devices (fast in-memory, no N+1 history queries)
            items_computed = []
            for idx, g in enumerate(target_gateways, start=1 if is_full_fleet else start_idx + 1):
                item = dict(g["table_item"])
                item["no"] = idx
                dev_id = g.get("raw_payload", {}).get("device_id") or item["id"]
                sla = sla_calculator_service.calculate_device_sla(
                    device_id=dev_id,
                    live_payload=g.get("raw_payload"),
                    date_range_str=req_dr,
                    skip_history_rows=True,
                    preloaded_alerts=preloaded_alerts.get(dev_id, []),
                    exclude_device_offline=True,
                )
                item["cpu_modem_uptime"] = sla["gateway_uptime_str"]
                item["cpu_modem_offline"] = sla["gateway_offline_str"]
                item["cpu_modem_success_rate"] = sla["gateway_sla_pct"]
                item["network_uptime"] = sla["cellular_uptime_str"]
                item["network_offline"] = sla["cellular_offline_str"]
                item["network_success_rate"] = sla["cellular_sla_pct"]
                cpu_sr = float(item["cpu_modem_success_rate"])
                net_sr = float(item["network_success_rate"])
                item["sla"] = round((cpu_sr + net_sr) / 2.0, 1)
                cell_events_r = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_modem", "cellular"] or ev.get("category") in ["CPU - Modem", "Seluler / Network", "Cellular Network", "Cellular"]]
                item["network_avg_rsrp"] = sla.get("avg_rsrp") if sla.get("avg_rsrp") is not None else item.get("network_avg_rsrp")
                item["modem_temp"] = sla.get("avg_temp") if sla.get("avg_temp") is not None else item.get("modem_temp")
                item["provider"] = self._normalize_provider(item.get("provider"))
                item["trouble_events_count"] = len(cell_events_r)
                try:
                    from app.services.cellular_service import cellular_service
                    if dev_id in cellular_service._live_gateways:
                        c_item = cellular_service._live_gateways[dev_id].get("item", {})
                        if c_item.get("cpu_modem") in ("Not Connected", "No Response"):
                            item["modem"] = "Not Detected"
                            item["cpu_modem"] = c_item.get("cpu_modem")
                        if c_item.get("sim_status") in ("Not Detected", "No SIM"):
                            item["sim_status"] = "Not Detected"
                            item["provider"] = "No SIM"
                            item["network_avg_rsrp"] = None
                except Exception:
                    pass
                try:
                    from app.services.sla_report_service import sla_report_service
                    s_cust = sla_report_service._live_gateways.get(dev_id, {}).get("customer")
                    if s_cust and s_cust != "-":
                        item["customer"] = s_cust
                    elif not item.get("customer") or item.get("customer") == "-":
                        item["customer"] = g.get("raw_payload", {}).get("customer") or "-"
                except Exception:
                    pass
                items_computed.append(item)
            if is_full_fleet:
                if len(self._fleet_cache) >= 12:
                    self._fleet_cache.clear()
                self._fleet_cache[fleet_cache_key] = {"ts": now_c_ts, "items": [dict(x) for x in items_computed]}

        if use_global_sort:
            is_desc = str(sort_dir or "desc").lower() == "desc"
            s_col = str(sort_by).strip().lower()

            def _sort_val(it: Dict[str, Any]):
                if s_col == "location":
                    return (0, str(it.get("location") or "").lower())
                if s_col == "modem_temp":
                    v = it.get("modem_temp")
                    return (1, 0.0) if v is None else (0, float(v))
                if s_col == "cpu_modem_uptime":
                    return (0, self._parse_duration_mins(it.get("cpu_modem_uptime")))
                if s_col == "cpu_modem_offline":
                    return (0, self._parse_duration_mins(it.get("cpu_modem_offline")))
                if s_col == "cpu_modem_success_rate":
                    return (0, float(it.get("cpu_modem_success_rate") or 0.0))
                if s_col == "network_uptime":
                    return (0, self._parse_duration_mins(it.get("network_uptime")))
                if s_col == "network_offline":
                    return (0, self._parse_duration_mins(it.get("network_offline")))
                if s_col == "network_success_rate":
                    return (0, float(it.get("network_success_rate") or 0.0))
                if s_col == "network_avg_rsrp":
                    v = it.get("network_avg_rsrp")
                    if v is None or v == 0:
                        return (1, 0.0)
                    return (0, float(v))
                if s_col == "sla":
                    return (0, float(it.get("sla") or 0.0))
                return (0, str(it.get("location") or "").lower())

            # Keep None/missing values always at bottom regardless of asc/desc
            valid_items = [it for it in items_computed if _sort_val(it)[0] == 0]
            null_items = [it for it in items_computed if _sort_val(it)[0] == 1]
            valid_items.sort(key=lambda it: _sort_val(it)[1], reverse=is_desc)
            sorted_all = valid_items + null_items
            items_slice = sorted_all[start_idx:end_idx]
            for i, it in enumerate(items_slice, start=start_idx + 1):
                it["no"] = i
        else:
            items_slice = items_computed

        return {
            "gateways": items_slice,
            "client_options": client_options,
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
        provider: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
    ) -> str:
        """Export real report data to CSV string format"""
        data = self.get_report(
            search=search,
            gateway_type=gateway_type,
            provider=provider,
            location=location,
            client=client,
            date_range=date_range,
            page=1,
            page_size=1000,
        )

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow([
            "No", "Device ID", "Location", "Client", "Type", "Avg Temperature (C)",
            "CPU-Modem Uptime", "CPU-Modem Downtime", "CPU-Modem Success Rate (%)",
            "Network Uptime", "Network Downtime", "Network Success Rate (%)",
            "Avg RSRP (dBm)", "UPTIME (%)",
        ])

        for g in data["gateways"]:
            raw_t = str(g.get("type") or "-")
            t_lbl = "SmartBox Black" if "hitam" in raw_t.lower() else ("SmartBox White" if "putih" in raw_t.lower() else raw_t)
            temp_v = g.get("modem_temp") if g.get("modem_temp") is not None else g.get("network_avg_temp")
            writer.writerow([
                g["no"], g["id"], g["location"], g.get("customer", "-"), t_lbl,
                temp_v if temp_v is not None else "-",
                g["cpu_modem_uptime"], g["cpu_modem_offline"], g["cpu_modem_success_rate"],
                g["network_uptime"], g["network_offline"], g.get("network_success_rate") if g.get("network_success_rate") is not None else "-",
                g["network_avg_rsrp"] if g.get("network_avg_rsrp") is not None else "-",
                g.get("sla") if g.get("sla") is not None else "-",
            ])

        return output.getvalue()

    def export_excel(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        provider: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = None,
    ) -> io.BytesIO:
        """Export real Cellular report data to Excel (.xlsx) format"""
        from app.utils.export.excel_helper import build_cellular_report_excel
        report = self.get_report(
            search=search,
            gateway_type=gateway_type,
            provider=provider,
            location=location,
            client=client,
            date_range=date_range,
            page=1,
            page_size=5000,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        return build_cellular_report_excel(
            gateways=report.get("gateways", []),
            summary=report.get("summary"),
            date_range=date_range,
        )

    def export_detail_pdf(
        self,
        gateway_id: str,
        date_range: Optional[str] = None,
    ) -> io.BytesIO:
        """Export detailed Cellular performance report to PDF (.pdf) format"""
        from app.utils.export.pdf_builder import build_cellular_detail_pdf
        detail = self.get_gateway_detail(gateway_id, date_range=date_range)
        return build_cellular_detail_pdf(detail, gateway_id, date_range=date_range)

    def get_gateway_detail(self, gateway_id: str, date_range: Optional[str] = None) -> Dict[str, Any]:
        """Detailed performance telemetry for a specific gateway in Cellular Report (30s cached)"""
        from app.services.sla_calculator_service import sla_calculator_service

        target_id_low = gateway_id.lower().strip()
        det_key = (target_id_low, (date_range or "").strip())
        now_ts = time.time()
        if not hasattr(self, "_detail_cache"):
            self._detail_cache: Dict[Any, Any] = {}
        cached_det = self._detail_cache.get(det_key)
        if cached_det and (now_ts - cached_det["ts"]) < 30.0:
            return cached_det["data"]

        target_gdata = None
        target_gid = None
        for gid, gdata in self._live_gateways.items():
            g_uuid = str(gdata.get("device_uuid") or gdata.get("detail_item", {}).get("device_uuid") or "").lower()
            if gid.lower() == target_id_low or (g_uuid and g_uuid == target_id_low) or target_id_low in gid.lower():
                target_gdata = gdata
                target_gid = gid
                break

        if not target_gdata and self._live_gateways:
            target_gid = list(self._live_gateways.keys())[0]
            target_gdata = list(self._live_gateways.values())[0]

        if target_gdata:
            from datetime import timezone, timedelta
            from app.services.sla_calculator_service import GAP_THRESHOLD_SECONDS, WIB
            detail = dict(target_gdata["detail_item"])
            from app.services.sla_report_service import sla_report_service
            detail["customer"] = (
                sla_report_service._live_gateways.get(target_gid, {}).get("customer")
                or target_gdata.get("table_item", {}).get("customer")
                or target_gdata.get("raw_payload", {}).get("customer")
                or "-"
            )
            req_dr = date_range or get_default_period_str()
            detail["period"] = req_dr
            raw_pl = target_gdata.get("raw_payload")
            last_seen_wib = sla_calculator_service._resolve_last_seen_wib(live_payload=raw_pl)
            is_gw_offline = bool(
                last_seen_wib
                and (datetime.now(timezone.utc).astimezone(WIB) - last_seen_wib).total_seconds() > GAP_THRESHOLD_SECONDS
            )
            if is_gw_offline:
                detail["status"] = "Offline"
            sla = sla_calculator_service.calculate_device_sla(
                device_id=target_gid,
                live_payload=raw_pl,
                date_range_str=req_dr,
                skip_history_rows=True,
                exclude_device_offline=True,
            )
            detail["period_hours"] = sla["period_hours_str"]
            detail["cpu_modem_uptime"] = sla.get("cpu_modem_uptime_str", sla["gateway_uptime_str"])
            detail["cpu_modem_uptime_pct"] = f"{sla.get('cpu_modem_success_rate', sla['gateway_sla_pct'])}%"
            detail["cpu_modem_offline"] = sla.get("cpu_modem_offline_str", sla["gateway_offline_str"])
            detail["cpu_modem_offline_pct"] = f"{round(100.0 - sla.get('cpu_modem_success_rate', sla['gateway_sla_pct']), 1)}%"
            detail["success_rate"] = f"{sla.get('cpu_modem_success_rate', sla['gateway_sla_pct'])}%"
            detail["success_rate_checks"] = "Target: ≥ 98.0%"
            detail["provider"] = self._normalize_provider(detail.get("provider"))
            raw_m = str(detail.get("modem") or "").strip()
            if "tidak terdeteksi" in raw_m.lower():
                detail["modem"] = "Not Detected"
            elif raw_m.upper() in ("", "N/A", "NONE"):
                detail["modem"] = "-"
            raw_ip = str(detail.get("ip_address") or "").strip()
            if raw_ip.upper() in ("", "N/A", "NONE"):
                detail["ip_address"] = "-"
            avg_rsrp_v = sla.get("avg_rsrp")
            avg_temp_v = sla.get("avg_temp")
            if is_gw_offline:
                detail["sim_status"] = detail.get("sim_status") or "Ready"
                detail["avg_response_time"] = f"{sla.get('avg_ping')} ms" if sla.get("avg_ping") is not None else "-"
                detail["avg_rsrp"] = f"{avg_rsrp_v} dBm" if avg_rsrp_v is not None and avg_rsrp_v != 0 else "-"
                detail["avg_modem_temp"] = f"{avg_temp_v}°C" if avg_temp_v is not None else "-"
                if sla.get("min_temp") is not None and sla.get("max_temp") is not None and sla["min_temp"] != sla["max_temp"]:
                    detail["temp_range"] = f"Min {sla['min_temp']}°C | Max {sla['max_temp']}°C"
                else:
                    detail["temp_range"] = "Last Recorded"
            else:
                if sla.get("avg_ping") is not None:
                    detail["avg_response_time"] = f"{sla['avg_ping']} ms"
                detail["avg_rsrp"] = f"{avg_rsrp_v} dBm" if avg_rsrp_v is not None and avg_rsrp_v != 0 else "-"
                detail["avg_modem_temp"] = f"{avg_temp_v}°C" if avg_temp_v is not None else "-"
                if sla.get("min_temp") is not None and sla.get("max_temp") is not None and sla["min_temp"] != sla["max_temp"]:
                    detail["temp_range"] = f"Min {sla['min_temp']}°C | Max {sla['max_temp']}°C"
                elif avg_temp_v is not None:
                    detail["temp_range"] = "High" if avg_temp_v >= 65 else ("Elevated" if avg_temp_v >= 50 else "Normal")
                else:
                    detail["temp_range"] = "-"
            detail["network_uptime"] = sla.get("network_uptime_str", sla["cellular_uptime_str"])
            detail["network_uptime_pct"] = f"{sla.get('network_success_rate', sla['cellular_sla_pct'])}%"
            detail["network_offline"] = sla.get("network_offline_str", sla["cellular_offline_str"])
            detail["network_offline_pct"] = f"{round(100.0 - sla.get('network_success_rate', sla['cellular_sla_pct']), 1)}%"
            cell_events_d = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_modem", "cellular"] or ev.get("category") in ["CPU - Modem", "Seluler / Network", "Cellular Network", "Cellular"]]

            try:
                from app.services.cellular_service import cellular_service
                cellular_service._sync_freshness()
                cell_live = cellular_service._live_gateways.get(target_gid, {})
                if not cell_live:
                    for k, v in cellular_service._live_gateways.items():
                        if k.lower() == target_gid.lower() or target_gid.lower() in k.lower():
                            cell_live = v
                            break
                cell_item = cell_live.get("item", {})

                is_cpu_down = (not is_gw_offline) and cell_item.get("cpu_modem") in ("Not Connected", "No Response")
                is_sim_down = (not is_gw_offline) and cell_item.get("sim_status") in ("Not Detected", "No SIM")

                if is_cpu_down:
                    detail["cpu_modem"] = cell_item.get("cpu_modem")
                    if not is_gw_offline:
                        detail["modem"] = "Not Detected"
                if is_sim_down:
                    detail["sim_status"] = "Not Detected"
                    detail["provider"] = "No SIM"
                    detail["avg_rsrp"] = "-"

                now_dt = datetime.now(timezone.utc).astimezone(WIB)
                today_iso = now_dt.strftime("%Y-%m-%d")

                # Dynamically resolve actual disconnect start time for active incident
                def _resolve_active_start_dt(metric_name: str) -> datetime:
                    # 1. End time of the most recent resolved incident today for this metric
                    m_evs = [
                        ev for ev in cell_events_d 
                        if (ev.get("metric") == metric_name or (metric_name == "cellular" and ev.get("category") in ["Seluler / Network", "Cellular Network", "Cellular"])) 
                        and ev.get("status") != "Active"
                    ]
                    if m_evs:
                        latest_ev = max(m_evs, key=lambda x: x.get("epoch") or 0.0)
                        e_end = latest_ev.get("end_time") or latest_ev.get("start_time")
                        if e_end and len(str(e_end)) >= 19:
                            try:
                                return datetime.strptime(str(e_end)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                            except Exception:
                                pass
                    # 2. Check last_incident in cell_live
                    li_time = cell_live.get("detail", {}).get("last_incident", {}).get("time_wib")
                    if li_time:
                        import re
                        m = re.search(r'(\d{1,2})\s+([A-Za-z]+)\s+(\d{4}),?\s+(\d{2}:\d{2})', str(li_time))
                        if m:
                            try:
                                return datetime.strptime(f"{m.group(3)}-{m.group(2)}-{m.group(1)} {m.group(4)}:00", "%Y-%b-%d %H:%M:%S").replace(tzinfo=WIB)
                            except Exception:
                                pass
                    # 3. Check cell_item.get("last_update") or cell_live detail last_update
                    lu = cell_item.get("last_update") or cell_live.get("detail", {}).get("last_update")
                    if lu and len(str(lu)) >= 19:
                        try:
                            return datetime.strptime(str(lu)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                        except Exception:
                            pass
                    # 4. Fallback to now_dt - 1 minute
                    return now_dt - timedelta(minutes=1)

                # If sub-system is currently disconnected, ensure active ongoing incident exists in Incident History
                if is_cpu_down:
                    has_active_cpu = any(ev.get("metric") == "cpu_modem" and ev.get("status") == "Active" for ev in cell_events_d)
                    if not has_active_cpu:
                        st_dt = _resolve_active_start_dt("cpu_modem")
                        if st_dt > now_dt:
                            st_dt = now_dt
                        st_str = st_dt.strftime("%Y-%m-%d %H:%M:%S")
                        dur_sec = max(60.0, (now_dt - st_dt).total_seconds())
                        dur_m = int(round(dur_sec / 60.0))
                        dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                        cell_events_d.insert(0, {
                            "no": 1,
                            "start_time": st_str,
                            "end_time": "Now (Ongoing)",
                            "duration": dur_str,
                            "duration_minutes": float(dur_m),
                            "category": "CPU - Modem",
                            "metric": "cpu_modem",
                            "date_str": today_iso,
                            "day_downtime_minutes": float(dur_m),
                            "title": "Modem USB Port Communication Lost (CPU–Modem Disconnected)",
                            "description": "Modem USB Port Communication Lost (CPU–Modem Disconnected)",
                            "cause": "Serial USB port /dev/ttyUSB disconnected from CPU. Device lost serial communication with Quectel Modem.",
                            "reason": "Serial USB port /dev/ttyUSB disconnected from CPU. Device lost serial communication with Quectel Modem.",
                            "status": "Active",
                            "telemetry_history_id": None,
                            "_raw_dt": st_dt,
                            "epoch": st_dt.timestamp(),
                        })

                if is_sim_down:
                    has_active_sim = any(ev.get("metric") == "cellular" and ev.get("status") == "Active" for ev in cell_events_d)
                    if not has_active_sim:
                        st_dt = _resolve_active_start_dt("cellular")
                        if st_dt > now_dt:
                            st_dt = now_dt
                        st_str = st_dt.strftime("%Y-%m-%d %H:%M:%S")
                        dur_sec = max(60.0, (now_dt - st_dt).total_seconds())
                        dur_m = int(round(dur_sec / 60.0))
                        dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                        cell_events_d.insert(0, {
                            "no": 1,
                            "start_time": st_str,
                            "end_time": "Now (Ongoing)",
                            "duration": dur_str,
                            "duration_minutes": float(dur_m),
                            "category": "Cellular Network",
                            "metric": "cellular",
                            "date_str": today_iso,
                            "day_downtime_minutes": float(dur_m),
                            "title": "Cellular Network Connection Disconnected (SIM Not Detected)",
                            "description": "Cellular Network Connection Disconnected (SIM Not Detected)",
                            "cause": "Modem SIM card tray reports no valid SIM card detected (SIM Not Detected). Cellular data transmission halted.",
                            "reason": "Modem SIM card tray reports no valid SIM card detected (SIM Not Detected). Cellular data transmission halted.",
                            "status": "Active",
                            "telemetry_history_id": None,
                            "_raw_dt": st_dt,
                            "epoch": st_dt.timestamp(),
                        })

                # Strictly sort: Active events first on top, followed by newest resolved events descending
                cell_events_d.sort(key=lambda x: (0 if x.get("status") == "Active" else 1, -(x.get("epoch") or 0.0)))

                for idx, ev in enumerate(cell_events_d, 1):
                    ev["no"] = idx
            except Exception as e:
                logger.error(f"Error syncing cellular live events: {e}")

            detail["total_gangguan"] = f"{len(cell_events_d)} events"
            if sla.get("timeline_tracks") and sla["timeline_tracks"][0].get("segments"):
                detail["timeline_segments"] = sla["timeline_tracks"][0]["segments"]
            detail["trouble_events"] = cell_events_d
            detail["daily_breakdown"] = sla.get("daily_breakdown", [])
            detail["daily_summary"] = sla.get("daily_summary")
            if len(self._detail_cache) > 100:
                self._detail_cache.clear()
            self._detail_cache[det_key] = {"ts": now_ts, "data": detail}
            return detail

        return {
            "id": gateway_id,
            "location": f"Gateway {gateway_id}",
            "type": "SmartBox",
            "model": "-",
            "modem": "-",
            "provider": "-",
            "sim_number": "-",
            "period": date_range or get_default_period_str(),

            "kpis": {},
            "timeline": [],
            "trouble_events": [],
        }

    def get_incident_evidence(
        self,
        gateway_id: str,
        start_time: str,
        end_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch real telemetry snapshot & timestamped system logs around a specific incident window."""
        from datetime import timezone, timedelta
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
            return {"snapshot": None, "system_logs": []}

        # Query window: [start - 15m, end + 10m] in naive UTC
        win_s_utc = (st_wib - timedelta(minutes=15)).astimezone(timezone.utc).replace(tzinfo=None)
        win_e_utc = (en_wib + timedelta(minutes=10)).astimezone(timezone.utc).replace(tzinfo=None)
        log_s_wib = st_wib - timedelta(minutes=2)
        log_e_wib = en_wib + timedelta(minutes=2)

        db = SessionLocal()
        try:
            dev = (
                db.query(Device)
                .filter(Device.name == gateway_id)
                .first()
            )
            if not dev:
                return {"snapshot": None, "system_logs": []}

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

            # Fallback: if no rows in window (e.g. device was offline), get last telemetry before start_time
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

            snapshot = None
            evidence_summary = None
            seen_logs = set()
            matched_logs = []

            # Pick the telemetry row closest to start_time:
            # 1) prefer a row inside [start_time, end_time] that actually shows the fault,
            # 2) otherwise pick the last row <= start_time
            best_row = None
            for r in rows:
                r_wib = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                if st_wib <= r_wib <= en_wib:
                    best_row = r
                    break
            if not best_row:
                for r in rows:
                    r_wib = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                    if r_wib <= st_wib:
                        best_row = r
            if not best_row and rows:
                best_row = rows[0]

            if best_row:
                pl = best_row.raw_payload or {}
                r_wib = best_row.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if best_row.recorded_at.tzinfo is None else best_row.recorded_at.astimezone(WIB)
                sim_info = pl.get("cellular_sim", {}) or {}
                sig_info = sim_info.get("signal", {}) or {}
                traffic_info = sim_info.get("data_traffic", {}) or {}
                modem_info = pl.get("modem_usb", {}) or {}
                hw_conn = pl.get("hardware_connections", {}) or {}
                gw_sys = pl.get("gateway_system", {}) or {}
                cpu_info = gw_sys.get("cpu", {}) or {}

                csq = sig_info.get("csq") if sig_info.get("csq") is not None else best_row.signal_csq
                rsrp = sig_info.get("rssi_dbm")
                if rsrp is None and csq is not None and 0 < csq <= 31:
                    rsrp = -113 + (2 * int(csq))

                modem_usb_raw = (hw_conn.get("modem_usb", {}) or {}).get("status") or ("CONNECTED" if modem_info.get("connected") else "DISCONNECTED")
                sim_raw = (hw_conn.get("cellular_sim", {}) or {}).get("status") or ("CONNECTED" if sim_info.get("sim_inserted") else "NOT_DETECTED")
                data_flow_raw = (hw_conn.get("cellular_data_flow", {}) or {}).get("status") or "-"
                prov_clean = self._normalize_provider(sim_info.get("operator") or "-")
                ip_raw = traffic_info.get("cellular_ip") or "-"
                ip_val = "-" if str(ip_raw).strip().upper() in ("", "N/A", "NONE", "-") else str(ip_raw).strip()
                rsrp_str = f"{rsrp} dBm" if rsrp is not None else "-"
                ports = [p for p in (modem_info.get("serial_ports") or []) if p.get("exists")]
                iface_raw = traffic_info.get("interface") or (modem_info.get("service_status", {}) or {}).get("cellular_interface") or "ppp0"
                iface = "-" if str(iface_raw).strip().upper() in ("", "NONE", "N/A") else str(iface_raw).strip()
                raw_modem_model = str(modem_info.get("model") or "-").strip()
                modem_model_clean = "Not Detected" if "tidak terdeteksi" in raw_modem_model.lower() or raw_modem_model in ("", "N/A", "None") else raw_modem_model

                modem_usb_label = "Connected" if str(modem_usb_raw).upper() == "CONNECTED" else "Disconnected"
                sim_label = "Active" if str(sim_raw).upper() in ("CONNECTED", "ACTIVE") else "Not Detected"
                data_flow_label = "Connected" if str(data_flow_raw).upper() == "CONNECTED" else "Disconnected"

                snapshot = {
                    "recorded_at": r_wib.strftime("%d %b %Y %H:%M:%S WIB"),
                    "modem_usb": modem_usb_label,
                    "sim_status": sim_label,
                    "provider": prov_clean,
                    "data_flow": data_flow_label,
                    "csq": csq,
                    "rsrp_dbm": rsrp_str,
                    "ip_address": ip_val,
                    "ping_ms": f"{round(float(traffic_info['ping_ms']), 1)} ms" if traffic_info.get("ping_ms") is not None else "-",
                    "cpu_temp": f"{round(float(cpu_info['temperature_c']), 1)}°C" if cpu_info.get("temperature_c") is not None else "-",
                }

                # Build 1-line real structured evidence (matching Cellular Menu style — zero made-up prose)
                if modem_usb_label != "Connected":
                    evidence_summary = (
                        f"USB modem port disconnected (serial_ports: {len(ports)}, modem: {modem_model_clean}) "
                        f"· Recorded at {snapshot['recorded_at']}"
                    )
                elif sim_label != "Active":
                    evidence_summary = (
                        f"SIM card not detected in modem tray (modem: {modem_model_clean}) "
                        f"· Recorded at {snapshot['recorded_at']}"
                    )
                else:
                    csq_part = f"CSQ {csq}" if csq is not None else "CSQ -"
                    evidence_summary = (
                        f"Cellular data flow {data_flow_label} (interface: {iface}, IP: {ip_val}, signal: {rsrp_str} / {csq_part}, provider: {prov_clean}) "
                        f"· Recorded at {snapshot['recorded_at']}"
                    )

            # Collect ONLY cellular/modem-relevant system log lines inside [start - 1m, end + 1m] (strict whitelist!)
            log_s_strict = st_wib - timedelta(minutes=1)
            log_e_strict = en_wib + timedelta(minutes=1)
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
                    # Strict whitelist: ONLY cellular / modem / internet / ppp / sim / csq lines
                    if not any(k in low for k in ("ppp", "seluler", "modem", "sim", "csq", "internet", "ttyusb", "quectel")):
                        continue
                    # Never include heartbeat summary dumps or unrelated NVR/power/storage lines
                    if any(skip in low for skip in ("harddisk", "nvr", "kamera", "camera", "adaptor", "undervoltage", "kapasitas partisi", "flash storage", "zigbee")):
                        continue
                    if s_line.startswith("[") and len(s_line) >= 21 and s_line[5] == "-":
                        l_dt = _parse_wib(s_line[1:20])
                        if l_dt and (l_dt < log_s_strict or l_dt > log_e_strict):
                            continue
                    seen_logs.add(s_line)
                    is_err = any(k in low for k in ("terputus", "tidak terdeteksi", "csq 99", "tidak memiliki koneksi", "belum aktif", "timeout", "not detected", "no sim", "[err", "[crit", "disconnected", "fail"))
                    matched_logs.append({
                        "line": s_line,
                        "is_error": is_err,
                    })

            matched_logs.sort(key=lambda x: x["line"][:21])
            return {
                "evidence_summary": evidence_summary,
                "snapshot": snapshot,
                "system_logs": matched_logs[:8],
            }
        finally:
            db.close()


cellular_report_service = CellularReportService()
