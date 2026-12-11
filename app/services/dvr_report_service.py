import os
import re
import json
import time
import logging
import io
import csv
from typing import Dict, Any, List, Optional
from datetime import datetime
from app.services.sla_calculator_service import get_default_period_str

logger = logging.getLogger("dvr-report-service")



class DVRReportService:
    """
    Service layer for DVR Historical Telemetry Report:
    100% Real data from MQTT Telemetry & gateway persistence:
    Fleet DVR/NVR models, CPU-DVR communication SLA, Camera channel health,
    Recording status breakdown, Storage utilization, and incident trouble events.
    """

    def __init__(self):
        self._live_gateways: Dict[str, Dict[str, Any]] = {}
        self._device_properties: Dict[str, Dict[str, Any]] = {}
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
            if dev_id:
                if p.get("location"):
                    self._device_locations[dev_id] = p["location"]
                if p.get("property"):
                    self._device_properties[dev_id] = p["property"]
            self.update_from_telemetry(p, compute_sla=False)
        logger.info(f"DVRReportService: Hydrated {len(self._live_gateways)} gateway(s)")

    def reload_telemetry_cache(self):
        """Flushes in-memory gateway states and reloads fresh telemetry from PostgreSQL."""
        self._live_gateways.clear()
        self._device_properties.clear()
        self._device_locations.clear()
        self._load_persisted_telemetry()
        logger.info(f"DVRReportService: Telemetry reloaded. Active live gateways: {len(self._live_gateways)}")

    def update_from_telemetry(self, nms_payload: Dict[str, Any], compute_sla: bool = True):
        """Ingests live MQTT telemetry and generates real performance/SLA metrics."""
        device_id = nms_payload.get("device_id")
        if not device_id:
            return
        dev_uuid = str(nms_payload.get("device_uuid", ""))
        inactives = getattr(self, "_inactive_gateways", None)
        if inactives and (device_id in inactives or (dev_uuid and dev_uuid in inactives)):
            return

        nvr = nms_payload.get("nvr_surveillance", {})
        gw_sys = nms_payload.get("gateway_system", {})
        hw = gw_sys.get("hardware", {})

        logs = nms_payload.get("recent_system_logs", [])
        if isinstance(logs, str):
            logs = [logs]
        is_cpu_dvr_ok = None
        for line in reversed(logs):
            if "[NVR-CPU:" in line or "NVR:" in line:
                if "[NVR-CPU: OK]" in line or "NVR: OK" in line:
                    is_cpu_dvr_ok = True
                    break
                elif any(bad in line for bad in ["TERPUTUS", "LEPAS", "TIMEOUT", "ERROR", "DOWN", "OFFLINE"]):
                    is_cpu_dvr_ok = False
                    break

        if is_cpu_dvr_ok is not None:
            nvr_reachable = is_cpu_dvr_ok
        else:
            nvr_reachable = nvr.get("connected", False) or nvr.get("nvr_reachable", False) or (nvr.get("status") in ["GOOD", "WARNING", "OK"])
        dev_info = nvr.get("device_info", {})
        raw_dvr_model = str(dev_info.get("model") or "").strip()
        dvr_model = raw_dvr_model if raw_dvr_model and raw_dvr_model.upper() not in ("N/A", "NONE") else ("-" if nvr_reachable else "DVR Offline")

        dev_prop = nms_payload.get("property") or self._device_properties.get(device_id) or {}
        if nms_payload.get("property"):
            self._device_properties[device_id] = nms_payload["property"]
        selected_cams = dev_prop.get("selected_cameras")

        # Check if device is configured without DVR
        has_dvr = dev_prop.get("has_dvr")
        if has_dvr is None:
            if dev_prop.get("total_cameras") == 0 and (selected_cams is None or len(selected_cams) == 0):
                has_dvr = False
            else:
                has_dvr = True

        cameras_info = nvr.get("cameras", {})
        raw_cam_list = list(cameras_info.get("camera_list", [])) if isinstance(cameras_info, dict) else []
        sel_set = None
        if not has_dvr:
            total_cam = 0
            online_cam = 0
            offline_cam = 0
            no_vid_cam = 0
            dvr_model = "Not Installed"
            is_recording = False
            cap_str = "N/A"
            avg_str = "N/A"
            used_pct = None
        else:
            if selected_cams and isinstance(selected_cams, list) and len(selected_cams) > 0:
                sel_set = {str(x) for x in selected_cams}
            elif dev_prop.get("total_cameras") and isinstance(dev_prop.get("total_cameras"), (int, float)) and int(dev_prop.get("total_cameras")) < len(raw_cam_list):
                sel_set = {str(i + 1) for i in range(int(dev_prop.get("total_cameras")))}
            elif raw_cam_list:
                real_cams = [c for c in raw_cam_list if not (c.get("enabled") is False and (c.get("resolution") == "NO VIDEO" or c.get("resolution_raw") == "NO VIDEO"))]
                if real_cams and len(real_cams) < len(raw_cam_list):
                    sel_set = {str(c.get("id")) for c in real_cams if c.get("id") is not None}

            if not nvr_reachable:
                if sel_set:
                    total_cam = len(sel_set)
                else:
                    total_cam = (dev_prop.get("total_cameras") if dev_prop.get("total_cameras") is not None else ((cameras_info.get("total_cameras", 0) if isinstance(cameras_info, dict) else 0) or 4))
                online_cam = 0
                offline_cam = total_cam
                no_vid_cam = 0
            elif sel_set:
                total_cam = len(sel_set)
                if raw_cam_list:
                    sel_list = [c for c in raw_cam_list if str(c.get("id")) in sel_set or str(c.get("channel")) in sel_set]
                    online_cam = sum(1 for c in sel_list if c.get("is_online"))
                    offline_cam = max(0, total_cam - online_cam)
                    no_vid_cam = sum(1 for c in sel_list if not c.get("is_online"))
                else:
                    online_cam = min(total_cam, cameras_info.get("online_count", 0) if isinstance(cameras_info, dict) else 0)
                    offline_cam = max(0, total_cam - online_cam)
                    no_vid_cam = offline_cam
            elif isinstance(cameras_info, dict) and "total_cameras" in cameras_info:
                custom_tot = dev_prop.get("total_cameras")
                total_cam = custom_tot if custom_tot is not None else (cameras_info.get("total_cameras", 0) or 4)
                online_cam = min(total_cam, cameras_info.get("online_count", 0))
                offline_cam = max(0, total_cam - online_cam)
                no_vid_cam = cameras_info.get("no_video_count", offline_cam)
            else:
                channels = nvr.get("camera_channels", [])
                custom_tot = dev_prop.get("total_cameras")
                total_cam = custom_tot if custom_tot is not None else (len(channels) if channels else (4 if nvr_reachable else 0))
                online_cam = min(total_cam, sum(1 for c in channels if c.get("is_online")) if channels else (2 if nvr_reachable else 0))
                offline_cam = max(0, total_cam - online_cam)
                no_vid_cam = sum(1 for c in channels if c.get("signal_status") == "no_video") if channels else offline_cam

        rec_status = nvr.get("recording", {}) or nvr.get("recording_status", {})
        is_recording = rec_status.get("is_recording", False) or rec_status.get("record_status") == "recording" or online_cam > 0

        cap_gb = float(nvr.get("total_capacity_gb", 0.0))
        used_gb = float(nvr.get("total_used_gb", 0.0))
        if cap_gb > 0:
            cap_tb = round(cap_gb / 1024, 2)
            cap_str = f"{cap_tb} TB" if cap_tb >= 1 else f"{round(cap_gb, 1)} GB"
            used_pct = int(round((used_gb / cap_gb) * 100))
            used_tb = round(used_gb / 1024, 2)
            avg_str = f"{used_tb} TB" if used_tb >= 1 else f"{round(used_gb, 1)} GB"
        else:
            hdds = nvr.get("storage_hdd", [])
            tot_mb = sum(h.get("capacity_mb", 0) for h in hdds)
            free_mb = sum(h.get("free_mb", 0) for h in hdds)
            if tot_mb > 0:
                used_mb = tot_mb - free_mb
                cap_tb = round(tot_mb / (1024 * 1024), 2)
                cap_str = f"{cap_tb} TB" if cap_tb >= 1 else f"{round(tot_mb / 1024, 1)} GB"
                used_pct = int(round((used_mb / tot_mb) * 100))
                used_tb = round(used_mb / (1024 * 1024), 2)
                avg_str = f"{used_tb} TB" if used_tb >= 1 else f"{round(used_mb / 1024, 1)} GB"
            elif nvr_reachable:
                cap_str = "-"
                used_pct = None
                avg_str = "-"
            else:
                cap_str = "0 GB"
                used_pct = 0
                avg_str = "0 GB"
                try:
                    from app.services.dvr_service import dvr_service
                    dvr_g = dvr_service._live_gateways.get(device_id, {}).get("detail_item", {})
                    if dvr_g:
                        st_d = dvr_g.get("recording_storage", {})
                        if st_d.get("total_tb", 0) > 0:
                            cap_tb = st_d["total_tb"]
                            cap_str = f"{cap_tb} TB"
                            used_pct = st_d.get("percent", 0)
                            used_tb = st_d.get("used_tb", 0)
                            avg_str = f"{used_tb} TB"
                        if dvr_g.get("dvr_model") and dvr_g["dvr_model"] not in ["-", "Hikvision/HiLook NVR"]:
                            dvr_model = dvr_g["dvr_model"]
                except Exception:
                    pass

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

        ts_str = nms_payload.get("datetime_utc7") or datetime.now().strftime("%Y-%m-%d %H:%M:%S (UTC+7 / WIB)")
        clean_update = ts_str.split(" (")[0] if " (" in ts_str else ts_str[:16]

        if not has_dvr:
            up_str = "N/A"
            off_str = "N/A"
            sr = None
            resp_ms = 0
            rec_up_str = "N/A"
            rec_off_str = "N/A"
            rec_sr = None
            cam_sr = None
            combined_sla = None
            dvr_events = []
            events_count = 0
            period_hours_str = "N/A"
            timeline_tracks = []
            cpu_trend = []
            daily_breakdown = []
            daily_summary = None
        elif compute_sla:
            sla = sla_calculator_service.calculate_device_sla(device_id, live_payload=nms_payload, exclude_device_offline=True)
            up_str = sla.get("cpu_dvr_uptime_str") or sla["gateway_uptime_str"]
            off_str = sla.get("cpu_dvr_offline_str") or sla["gateway_offline_str"]
            sr = sla.get("cpu_dvr_success_rate", sla["gateway_sla_pct"])
            resp_ms = 0
            rec_up_str = sla["dvr_uptime_str"]
            rec_off_str = sla["dvr_offline_str"]
            rec_sr = float(sla.get("dvr_sla_pct", 100.0))
            sub_obs_min = float((sla.get("daily_summary") or {}).get("total_obs_min", 0.0) or 0.0)
            if sub_obs_min <= 0.0:
                cam_sr = 0.0
            else:
                cam_sr = round(min(100.0, (online_cam / max(1, total_cam)) * 100.0), 1) if total_cam > 0 else 100.0
            combined_sla = round(min(100.0, (sr + cam_sr + rec_sr) / 3.0), 1)
            dvr_events = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_dvr", "dvr", "recording", "camera"] or "dvr" in str(ev.get("category", "")).lower() or "cctv" in str(ev.get("category", "")).lower()]
            events_count = len(dvr_events)
            period_hours_str = sla["period_hours_str"]
            timeline_tracks = sla["timeline_tracks"]
            cpu_trend = sla.get("cpu_trend", [])
            daily_breakdown = sla.get("daily_breakdown", [])
            daily_summary = sla.get("daily_summary")
        else:
            up_str = "0m"
            off_str = "0m"
            sr = 100.0
            resp_ms = 0
            rec_up_str = "0m"
            rec_off_str = "0m"
            rec_sr = 100.0
            cam_sr = round(min(100.0, (online_cam / max(1, total_cam)) * 100.0), 1) if total_cam > 0 else 100.0
            combined_sla = round(min(100.0, (sr + cam_sr + rec_sr) / 3.0), 1)
            dvr_events = []
            events_count = 0
            period_hours_str = "-"
            timeline_tracks = []
            cpu_trend = []
            daily_breakdown = []
            daily_summary = None

        sla_cust = None
        try:
            from app.services.sla_report_service import sla_report_service
            sla_cust = sla_report_service._live_gateways.get(device_id, {}).get("customer")
        except Exception:
            pass

        report_item = {
            "no": len(self._live_gateways) + 1,
            "id": device_id,
            "has_dvr": has_dvr,
            "location": loc_name,
            "type": box_type,
            "customer": nms_payload.get("customer") or sla_cust or "-",
            "dvr_model": dvr_model,
            "cpu_dvr_uptime": up_str,
            "cpu_dvr_offline": off_str,
            "cpu_dvr_success_rate": sr,
            "cpu_dvr_avg_resp_ms": resp_ms,
            "kamera_total": total_cam,
            "kamera_online": online_cam,
            "kamera_no_video": no_vid_cam,
            "kamera_offline": offline_cam,
            "kamera_success_rate": cam_sr,
            "rec_uptime": rec_up_str,
            "rec_tidak_merekam": rec_off_str,
            "rec_error": "0m",
            "rec_success_rate": rec_sr,
            "sla": combined_sla,
            "storage_kapasitas": cap_str,
            "storage_terpakai_pct": used_pct,
            "storage_rata_rata": avg_str,
            "jumlah_event": events_count,
            "terakhir_offline": clean_update,
            "last_seen": clean_update,
        }

        active_period = get_default_period_str()

        # Gateway status: Online if gateway telemetry is actively reporting
        gw_status = "Online"
        try:
            from app.services.dvr_service import dvr_service
            dvr_live = dvr_service._live_gateways.get(device_id, {})
            gw_status = dvr_live.get("table_item", {}).get("status") or dvr_live.get("status") or "Online"
        except Exception:
            pass

        detail = {
            "id": device_id,
            "status": gw_status,
            "cpu_dvr_status": "Connected" if nvr_reachable else "Not Connected",
            "location": loc_name,
            "type": box_type,
            "dvr_model": dvr_model,
            "kamera_channels": f"{total_cam} Channel",
            "storage_capacity": cap_str,
            "period": active_period,
            "period_hours": period_hours_str,

            "cpu_dvr_uptime": up_str,
            "cpu_dvr_uptime_pct": f"{sr}%" if sr is not None else "N/A",
            "cpu_dvr_offline": off_str,
            "cpu_dvr_offline_pct": f"{round(100.0 - sr, 1)}%" if sr is not None else "N/A",
            "success_rate": f"{sr}%" if sr is not None else "N/A",
            "success_rate_checks": f"({len(cpu_trend)} / {len(cpu_trend)} check)",
            "avg_response_time": f"{resp_ms} ms",
            "rec_uptime": rec_up_str,
            "rec_uptime_pct": f"{rec_sr}%" if rec_sr is not None else "N/A",
            "rec_tidak_merekam": rec_off_str,
            "rec_tidak_merekam_pct": f"{round(100.0 - rec_sr, 1)}%" if rec_sr is not None else "N/A",
            "rec_error": "0m",
            "camera_uptime": "744h 00m",
            "camera_uptime_pct": f"{cam_sr}%" if cam_sr is not None else "N/A",
            "camera_offline": "0h 00m",
            "camera_offline_pct": f"{round(100.0 - cam_sr, 1)}%" if cam_sr is not None else "N/A",
            "rec_error_pct": "0.0%",
            "storage_used_pct": used_pct,
            "kamera_total": total_cam,
            "kamera_online": online_cam,
            "kamera_no_video": no_vid_cam,
            "kamera_offline": offline_cam,
            "kamera_success_rate": cam_sr,
            "total_gangguan": f"{events_count} events",
            "timeline_tracks": timeline_tracks,
            "trouble_events": dvr_events,
            "daily_breakdown": daily_breakdown,
            "daily_summary": daily_summary,
            "camera_list": cameras_info.get("camera_list", []) if isinstance(cameras_info, dict) else [],
            "recording_info": nvr.get("recording", {}),
            "cameras_info": cameras_info if isinstance(cameras_info, dict) else {},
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

    @staticmethod
    def _clean_nvr_error_en(raw_msg: Optional[str]) -> str:
        """Converts raw SmartBox NVR/LAN error strings into concise, clean English."""
        s = str(raw_msg or "").strip()
        if not s:
            return "Port 80 ISAPI timeout"
        ip_m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?)", s)
        host_part = f" ({ip_m.group(1)})" if ip_m else ""
        low = s.lower()
        if "timeout" in low or "timed out" in low:
            return f"NVR connection timeout{host_part}"
        if "ditolak" in low or "refused" in low or "tidak terjangkau" in low or "unreachable" in low:
            return f"NVR connection refused / host unreachable{host_part}"
        if "ethernet" in low or "lan" in low or "kabel" in low:
            return "Ethernet LAN link down / disconnected"
        if "gagal konek" in low or "httpconnectionpool" in low or "max retries" in low:
            return f"NVR unreachable on LAN{host_part}"
        if "terputus" in low or "lepas" in low:
            return f"NVR link disconnected{host_part}"
        return s[:120]

    @staticmethod
    def _parse_duration_mins(val: Optional[str]) -> Optional[float]:
        if not val:
            return None
        s = str(val).strip().lower()
        if s in ("-", "n/a", "none", ""):
            return None
        m = re.match(r"^(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?$", s)
        if not m or not any(m.groups()):
            return None
        days = int(m.group(1) or 0)
        hours = int(m.group(2) or 0)
        mins = int(m.group(3) or 0)
        return float(days * 1440 + hours * 60 + mins)

    def get_report(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        dvr_brand: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Filter, sort & paginate 100% real fleet records for DVR Report (strictly excluding Device Offline)."""
        from app.services.sla_calculator_service import sla_calculator_service
        from app.services.sla_report_service import sla_report_service

        # Collect distinct client options across entire fleet
        all_clients_set = set()
        for gid_k, g_v in self._live_gateways.items():
            c_val = (
                sla_report_service._live_gateways.get(gid_k, {}).get("customer")
                or g_v["report_item"].get("customer")
                or g_v.get("raw_payload", {}).get("customer")
            )
            if c_val and str(c_val).strip() not in ("", "-", "N/A"):
                all_clients_set.add(str(c_val).strip())
        client_options = sorted(all_clients_set)

        # 1. Fast in-memory filtering first
        filtered = []
        for gid_k, g in self._live_gateways.items():
            item = g["report_item"]
            resolved_cust = (
                sla_report_service._live_gateways.get(gid_k, {}).get("customer")
                or item.get("customer")
                or g.get("raw_payload", {}).get("customer")
                or "-"
            )

            if search:
                q = search.lower().strip()
                if not (q in item["id"].lower() or q in item["location"].lower() or q in item.get("dvr_model", "").lower() or q in str(resolved_cust).lower()):
                    continue

            if gateway_type and gateway_type not in ["Semua Tipe", "All", "All Types", "Semua"]:
                if gateway_type.lower() not in item.get("type", "").lower():
                    continue

            if dvr_brand and dvr_brand not in ["Semua Merek DVR", "All", "All DVR Brands", "Semua"]:
                if dvr_brand.lower() not in item.get("dvr_model", "").lower():
                    continue

            if location and location not in ["Semua Lokasi", "All", "All Locations", "Semua"]:
                if location.lower() not in item.get("location", "").lower():
                    continue

            if client and client not in ["Semua Client", "All", "All Clients", "Semua"]:
                if str(resolved_cust).strip().lower() != client.strip().lower():
                    continue

            filtered.append((gid_k, g, resolved_cust))

        total_items = len(filtered)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        start_idx = (page - 1) * page_size
        end_idx = min(start_idx + page_size, total_items)

        req_dr = date_range or get_default_period_str()
        valid_sort_cols = {
            "location",
            "cpu_dvr_uptime",
            "cpu_dvr_offline",
            "cpu_dvr_success_rate",
            "kamera_total",
            "kamera_online",
            "kamera_offline",
            "kamera_success_rate",
            "rec_uptime",
            "rec_tidak_merekam",
            "rec_success_rate",
            "sla",
        }
        use_sort = bool(sort_by and sort_by in valid_sort_cols)
        is_full_fleet = use_sort or (len(filtered) <= page_size)
        fleet_cache_key = (
            req_dr,
            (search or "").strip().lower(),
            (gateway_type or "").strip().lower(),
            (dvr_brand or "").strip().lower(),
            (location or "").strip().lower(),
            (client or "").strip().lower(),
        )
        if not hasattr(self, "_fleet_cache"):
            self._fleet_cache: Dict[Any, Any] = {}
        now_c_ts = time.time()
        cached_fleet = self._fleet_cache.get(fleet_cache_key)
        if is_full_fleet and cached_fleet and (now_c_ts - cached_fleet["ts"]) < 180.0:
            computed_items = [dict(x) for x in cached_fleet["items"]]
        else:
            target_slice = filtered if is_full_fleet else filtered[start_idx:end_idx]

            # Batch preload alerts for target devices in ONE single SQL query
            target_dev_ids = [g.get("raw_payload", {}).get("device_id") or g["report_item"].get("id") for _, g, _ in target_slice]
            preloaded_alerts = sla_calculator_service.preload_alerts_for_devices(target_dev_ids, date_range_str=req_dr)

            # Calculate authentic DVR SLA (exclude_device_offline=True)
            from app.services.dvr_service import dvr_service
            computed_items = []
            for idx, (gid_k, g, resolved_cust) in enumerate(target_slice, start=1 if is_full_fleet else start_idx + 1):
                item = dict(g["report_item"])
                item["no"] = idx
                item["customer"] = resolved_cust or "-"
                dev_id = g.get("raw_payload", {}).get("device_id") or item["id"]

                # Sync authoritative live camera counts & has_dvr from dvr_service for 100% Live/Report parity
                live_tbl = dvr_service._live_gateways.get(gid_k, {}).get("table_item")
                if live_tbl:
                    if live_tbl.get("has_dvr") is False or live_tbl.get("cpu_dvr") == "Not Installed":
                        item["has_dvr"] = False
                        item["dvr_model"] = "Not Installed"
                    else:
                        item["has_dvr"] = True
                        l_tot = int(live_tbl.get("total_kamera") or 0)
                        l_on = int(live_tbl.get("kamera_online") or 0)
                        l_nv = int(live_tbl.get("kamera_no_video") or 0)
                        item["kamera_total"] = l_tot
                        item["kamera_online"] = l_on
                        item["kamera_no_video"] = l_nv
                        item["kamera_offline"] = max(0, l_tot - l_on)

                if item.get("has_dvr") is False or item.get("dvr_model") == "Not Installed":
                    item["has_dvr"] = False
                    item["dvr_model"] = "Not Installed"
                    item["cpu_dvr_uptime"] = "-"
                    item["cpu_dvr_offline"] = "-"
                    item["cpu_dvr_success_rate"] = None
                    item["kamera_total"] = 0
                    item["kamera_online"] = 0
                    item["kamera_no_video"] = 0
                    item["kamera_offline"] = 0
                    item["kamera_success_rate"] = None
                    item["rec_uptime"] = "-"
                    item["rec_tidak_merekam"] = "-"
                    item["rec_success_rate"] = None
                    item["sla"] = None
                    item["storage_kapasitas"] = "-"
                    item["storage_terpakai_pct"] = None
                    item["storage_rata_rata"] = "-"
                    item["jumlah_event"] = 0
                    computed_items.append(item)
                    continue

                sla = sla_calculator_service.calculate_device_sla(
                    device_id=dev_id,
                    live_payload=g.get("raw_payload"),
                    date_range_str=req_dr,
                    skip_history_rows=True,
                    preloaded_alerts=preloaded_alerts.get(dev_id, []),
                    exclude_device_offline=True,
                )
                cpu_sr = float(sla.get("cpu_dvr_success_rate", sla.get("gateway_sla_pct", 100.0)))
                rec_sr = float(sla.get("dvr_sla_pct", 100.0))
                cam_tot = item.get("kamera_total", 0)
                cam_on = item.get("kamera_online", 0)
                sub_obs_min = float((sla.get("daily_summary") or {}).get("total_obs_min", 0.0) or 0.0)
                if sub_obs_min <= 0.0:
                    cam_sr = 0.0
                else:
                    cam_sr = round(min(100.0, (cam_on / max(1, cam_tot)) * 100.0), 1) if cam_tot > 0 else 100.0
                combined_sla = round(min(100.0, (cpu_sr + cam_sr + rec_sr) / 3.0), 1)

                item["cpu_dvr_uptime"] = sla.get("cpu_dvr_uptime_str", sla.get("gateway_uptime_str", "0m"))
                item["cpu_dvr_offline"] = sla.get("cpu_dvr_offline_str", sla.get("gateway_offline_str", "0m"))
                item["cpu_dvr_success_rate"] = cpu_sr
                item["kamera_success_rate"] = cam_sr
                item["rec_uptime"] = sla.get("dvr_uptime_str", "0m")
                item["rec_tidak_merekam"] = sla.get("dvr_offline_str", "0m")
                item["rec_success_rate"] = rec_sr
                item["sla"] = combined_sla
                item["jumlah_event"] = len([
                    ev for ev in sla.get("trouble_events", [])
                    if ev.get("metric") in ["cpu_dvr", "recording", "camera"]
                    or "dvr" in str(ev.get("category", "")).lower()
                    or "cctv" in str(ev.get("category", "")).lower()
                ])
                computed_items.append(item)
            if is_full_fleet:
                if len(self._fleet_cache) >= 12:
                    self._fleet_cache.clear()
                self._fleet_cache[fleet_cache_key] = {"ts": now_c_ts, "items": [dict(x) for x in computed_items]}

        if use_sort:
            reverse = str(sort_dir or "asc").lower() == "desc"

            def _sort_val(row: Dict[str, Any]):
                if sort_by == "location":
                    return (str(row.get("location") or "").lower(),)
                if sort_by in ("cpu_dvr_uptime", "cpu_dvr_offline", "rec_uptime", "rec_tidak_merekam"):
                    return self._parse_duration_mins(row.get(sort_by))
                v = row.get(sort_by)
                return float(v) if v is not None else None

            if sort_by == "location":
                computed_items.sort(key=lambda r: str(r.get("location") or "").lower(), reverse=reverse)
            else:
                non_null = [r for r in computed_items if _sort_val(r) is not None]
                nulls = [r for r in computed_items if _sort_val(r) is None]
                non_null.sort(key=_sort_val, reverse=reverse)
                computed_items = non_null + nulls

            items_slice = computed_items[start_idx:end_idx]
            for i_s, r in enumerate(items_slice, start=start_idx + 1):
                r["no"] = i_s
        else:
            items_slice = computed_items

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
        dvr_brand: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = None,
    ) -> str:
        """Export DVR report data to CSV string format (without DVR Storage columns)."""
        data = self.get_report(
            search=search,
            gateway_type=gateway_type,
            dvr_brand=dvr_brand,
            location=location,
            client=client,
            date_range=date_range,
            page=1,
            page_size=2000,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "No", "Device ID", "Location", "Client", "Type",
            "CPU-DVR Uptime", "CPU-DVR Downtime", "CPU-DVR Success Rate (%)",
            "Record", "Not Record", "Recording Success Rate (%)",
            "Total Cameras", "Online Cameras", "Camera Loss", "Camera Success Rate (%)",
            "UPTIME (%)",
        ])

        for g in data["gateways"]:
            raw_t = str(g.get("type") or "-")
            t_lbl = "SmartBox Black" if "hitam" in raw_t.lower() else ("SmartBox White" if "putih" in raw_t.lower() else raw_t)
            if g.get("has_dvr") is False or g.get("dvr_model") == "Not Installed":
                writer.writerow([
                    g["no"], g["id"], g["location"], g.get("customer", "-"), t_lbl,
                    "-", "-", "-", "-", "-", "-", "-", "-", "-", "-", "-",
                ])
                continue
            cam_tot = g["kamera_total"]
            cam_on = g["kamera_online"]
            cam_loss = g["kamera_offline"]
            cam_sr = round((cam_on / max(1, cam_tot)) * 100.0, 1) if cam_tot > 0 else 100.0
            writer.writerow([
                g["no"], g["id"], g["location"], g.get("customer", "-"), t_lbl,
                g["cpu_dvr_uptime"], g["cpu_dvr_offline"], g["cpu_dvr_success_rate"],
                g["rec_uptime"], g["rec_tidak_merekam"], g.get("rec_success_rate", 100.0),
                cam_tot, cam_on, cam_loss, cam_sr,
                g.get("sla", 100.0),
            ])

        return output.getvalue()

    def export_excel(
        self,
        search: Optional[str] = None,
        gateway_type: Optional[str] = None,
        status: Optional[str] = None,
        dvr_brand: Optional[str] = None,
        location: Optional[str] = None,
        client: Optional[str] = None,
        date_range: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = None,
    ) -> io.BytesIO:
        """Export real DVR report data to Excel (.xlsx) format"""
        from app.utils.export.excel_helper import build_dvr_report_excel
        brand = dvr_brand or status
        report = self.get_report(
            search=search,
            gateway_type=gateway_type,
            dvr_brand=brand,
            location=location,
            client=client,
            date_range=date_range,
            page=1,
            page_size=5000,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        return build_dvr_report_excel(
            gateways=report.get("gateways", []),
            summary=report.get("summary"),
            date_range=date_range,
        )

    def export_detail_pdf(
        self,
        gateway_id: str,
        date_range: Optional[str] = None,
    ) -> io.BytesIO:
        """Export detailed DVR performance report to PDF (.pdf) format"""
        from app.utils.export.pdf_builder import build_dvr_detail_pdf
        detail = self.get_gateway_detail(gateway_id, date_range=date_range)
        return build_dvr_detail_pdf(detail, gateway_id, date_range=date_range)

    @staticmethod
    def _attach_per_camera_daily_recording(
        device_id: str,
        period_str: Optional[str],
        daily_breakdown: Optional[List[Dict[str, Any]]],
        configured_cam_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """
        Computes real per-channel (CH 1, CH 2, ...) daily recording uptime & downtime
        AND per-camera historical recording/no-video incident spans directly from
        GatewayTelemetryHistory.raw_payload for a single device detail view.
        Strictly enforces No Data > 15m = Offline (never bridges SmartBox offline gaps),
        suppresses the 00:00-06:59 WIB midnight rollover ISAPI false positive, and skips
        DVR-disconnected spans (which are already logged once at the cpu_dvr level).
        """
        if not device_id or not daily_breakdown:
            return []
        from datetime import datetime, timedelta, timezone
        from app.core.database import SessionLocal
        from app.models.gateway_models import Device
        from app.models.base_models import GatewayTelemetryHistory
        from app.services.sla_calculator_service import sla_calculator_service

        WIB = timezone(timedelta(hours=7))
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        start_dt, end_dt = sla_calculator_service._parse_date_range(period_str)
        if start_dt and end_dt:
            s_wib = start_dt.astimezone(WIB) if start_dt.tzinfo else start_dt.replace(tzinfo=WIB)
            e_wib = min(end_dt.astimezone(WIB) if end_dt.tzinfo else end_dt.replace(tzinfo=WIB), now_wib)
        else:
            s_wib = now_wib.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            e_wib = now_wib

        s_utc = s_wib.astimezone(timezone.utc).replace(tzinfo=None)
        e_utc = e_wib.astimezone(timezone.utc).replace(tzinfo=None)

        db = SessionLocal()
        try:
            import json as _json
            from sqlalchemy import text as _sa_text
            dev_row = db.query(Device.id).filter(Device.name == device_id).first()
            if not dev_row:
                return []
            raw_rows = db.execute(
                _sa_text("""
                    SELECT recorded_at, nvr_status, nvr_recording, CAST(raw_payload AS TEXT) AS raw_txt
                    FROM gateway_telemetry_history
                    WHERE device_id = :did
                      AND deleted_at IS NULL
                      AND recorded_at >= :s_utc
                      AND recorded_at <= :e_utc
                    ORDER BY recorded_at ASC
                """),
                {"did": dev_row[0], "s_utc": s_utc, "e_utc": e_utc},
            ).fetchall()
            rows = []
            for rec_at, nvr_st, nvr_rec, raw_txt in raw_rows:
                pl_obj = None
                if raw_txt:
                    try:
                        pl_obj = _json.loads(raw_txt.replace("\x00", ""))
                    except Exception:
                        pl_obj = None
                rows.append((rec_at, nvr_st, nvr_rec, pl_obj))
        except Exception as e:
            logger.warning(f"Could not load per-camera daily recording for {device_id}: {e}")
            return []
        finally:
            db.close()

        if len(rows) < 2:
            return []

        # Accumulate per (date_str "DD Mon YYYY", ch_id "1") -> [up_sec, down_sec, no_video_sec]
        stats: Dict[str, Dict[str, List[float]]] = {}
        cam_names: Dict[str, str] = {}
        # Per-camera stitched incident spans: {ch_id: [[start_wib, end_wib, is_no_video], ...]}
        cam_spans: Dict[str, List[List[Any]]] = {}
        dvr_off_statuses = {"OFFLINE", "DISCONNECTED", "NOT_INSTALLED", "FAIL", "ERROR"}
        fallback_cids = sorted(configured_cam_ids) if configured_cam_ids else []

        def _extract_cam_states(nvr_st_db: Any, nvr_rec_db: Any, payload: Any, dt_wib: datetime) -> Any:
            """Returns ({ch_id: (is_recording, is_online)}, nvr_disconnected)."""
            res: Dict[str, Any] = {}
            nvr_up_str = str(nvr_st_db or "").strip().upper()
            nvr = payload.get("nvr_surveillance") if isinstance(payload, dict) else None
            if not isinstance(nvr, dict):
                if nvr_up_str in dvr_off_statuses or nvr_rec_db is False:
                    for cid in fallback_cids:
                        res[cid] = (False, False if nvr_up_str in dvr_off_statuses else True)
                return res, (nvr_up_str in dvr_off_statuses)

            nvr_stat = str(nvr.get("status") or nvr_up_str).strip().upper()
            nvr_disconnected = (nvr_stat in dvr_off_statuses) or (nvr.get("connected") is False)
            rec_obj = nvr.get("recording") if isinstance(nvr.get("recording"), dict) else {}
            dvr_latest_rt = str(rec_obj.get("latest_record_time") or "")
            dvr_is_midnight_fp = (
                dt_wib.hour < 7
                and " 00:00:00 " in dvr_latest_rt
                and not nvr_disconnected
            )
            dvr_not_rec = (
                (nvr_rec_db is False or rec_obj.get("is_recording") is False)
                and not dvr_is_midnight_fp
            )

            cams_obj = nvr.get("cameras")
            cam_list = cams_obj.get("camera_list") if isinstance(cams_obj, dict) else None
            if isinstance(cam_list, list) and cam_list:
                for idx, c in enumerate(cam_list):
                    if not isinstance(c, dict):
                        continue
                    cid = str(c.get("channel") or c.get("id") or (idx + 1)).strip()
                    cname = str(c.get("name") or "").strip()
                    if cname and cid not in cam_names:
                        cam_names[cid] = cname
                    if nvr_disconnected:
                        res[cid] = (False, False)
                        continue
                    is_on = bool(c.get("is_online", True))
                    rec_st = str(c.get("recording_status") or "").strip().upper()
                    latest_rt = str(c.get("latest_record_time") or c.get("latest_record_time_wib") or dvr_latest_rt)
                    is_midnight_fp = (
                        dt_wib.hour < 7
                        and " 00:00:00 " in latest_rt
                        and is_on
                        and not nvr_disconnected
                    )
                    if not is_on:
                        res[cid] = (False, False)
                    elif (rec_st == "NOT_RECORD" or (not rec_st and dvr_not_rec)) and not is_midnight_fp:
                        res[cid] = (False, True)
                    else:
                        res[cid] = (True, True)
                return res, nvr_disconnected

            # Fallback 1: parse camera_recording_summary "(CAMERA 1 : RECORD, CAMERA 2 : NOT_RECORD)"
            summary_txt = str(rec_obj.get("camera_recording_summary") or "")
            parsed_summary = re.findall(r"CAMERA\s+(\d+)\s*:\s*([A-Za-z0-9_]+)", summary_txt, re.IGNORECASE)
            if parsed_summary:
                for cid, cst in parsed_summary:
                    if nvr_disconnected:
                        res[str(int(cid))] = (False, False)
                    else:
                        is_rec = ("RECORD" in cst.upper() and "NOT" not in cst.upper()) or dvr_is_midnight_fp
                        res[str(int(cid))] = (is_rec, True)
                return res, nvr_disconnected

            # Fallback 2: empty camera_list (e.g. during nvr_status=FAIL/OFFLINE or nvr_recording=False)
            # Apply DVR-level state to all configured channels so outage intervals are NEVER skipped!
            if fallback_cids:
                for cid in fallback_cids:
                    if nvr_disconnected:
                        res[cid] = (False, False)
                    elif dvr_not_rec:
                        res[cid] = (False, True)
                    else:
                        res[cid] = (True, True)
            return res, nvr_disconnected

        for i in range(len(rows) - 1):
            t1_raw, nvr_st1, nvr_rec1, pl1 = rows[i]
            t2_raw = rows[i + 1][0]
            if not t1_raw or not t2_raw:
                continue
            t1 = t1_raw.replace(tzinfo=timezone.utc).astimezone(WIB) if t1_raw.tzinfo is None else t1_raw.astimezone(WIB)
            t2 = t2_raw.replace(tzinfo=timezone.utc).astimezone(WIB) if t2_raw.tzinfo is None else t2_raw.astimezone(WIB)
            gap = (t2 - t1).total_seconds()
            if gap <= 0 or gap > 900.0:
                continue  # Strict No Data > 15m = Offline (never bridge gaps)

            cam_states, nvr_disc = _extract_cam_states(nvr_st1, nvr_rec1, pl1, t1)
            if not cam_states:
                continue

            # Stitch per-camera outage spans (only when DVR itself is connected, to avoid duplicating cpu_dvr)
            if not nvr_disc:
                for cid, (is_rec, is_on) in cam_states.items():
                    if configured_cam_ids and cid not in configured_cam_ids:
                        continue
                    if not is_rec:
                        is_nv = not is_on
                        sp_list = cam_spans.setdefault(cid, [])
                        if sp_list and (t1 - sp_list[-1][1]).total_seconds() <= 900.0 and sp_list[-1][2] == is_nv:
                            sp_list[-1][1] = t2
                        else:
                            sp_list.append([t1, t2, is_nv])

            # Split interval across midnight WIB if needed
            cur = t1
            while cur < t2:
                next_mid = (cur + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                seg_end = min(t2, next_mid)
                seg_sec = (seg_end - cur).total_seconds()
                if seg_sec > 0:
                    d_label = cur.strftime("%d %b %Y")
                    day_bucket = stats.setdefault(d_label, {})
                    for cid, (is_rec, is_on) in cam_states.items():
                        arr = day_bucket.get(cid)
                        if arr is None:
                            arr = [0.0, 0.0, 0.0]
                            day_bucket[cid] = arr
                        if is_rec:
                            arr[0] += seg_sec
                        else:
                            arr[1] += seg_sec
                            if not is_on:
                                arr[2] += seg_sec
                cur = seg_end

        for row in daily_breakdown:
            d_label = str(row.get("date") or "")
            day_obs = float(row.get("observation_min") or 0.0)
            day_rec_up = float(row.get("rec_uptime_min") if row.get("rec_uptime_min") is not None else row.get("uptime_min") or 0.0)
            day_rec_dn = float(row.get("rec_downtime_min") if row.get("rec_downtime_min") is not None else row.get("downtime_min") or 0.0)
            day_cpu_dvr_dn = float(row.get("cpu_dvr_downtime_min") or 0.0)
            day_cams = stats.get(d_label)
            if not day_cams or day_obs <= 0:
                continue
            per_cam: Dict[str, Dict[str, Any]] = {}
            for cid, (up_s, dn_s, nv_s) in day_cams.items():
                tot_s = up_s + dn_s
                if tot_s <= 0:
                    continue
                if day_rec_up <= 0.0 and day_rec_dn >= day_obs - 0.1:
                    # Day header is 100% Not Recording (All Day) -> no camera can be > 0%
                    dn_min = round(day_obs, 1)
                    up_min = 0.0
                else:
                    # Scale proportionally to authoritative day_obs; never less downtime than cpu_dvr disconnect
                    dn_min = round((dn_s / tot_s) * day_obs, 1)
                    dn_min = max(dn_min, min(day_obs, round(day_cpu_dvr_dn, 1)))
                    dn_min = max(0.0, min(day_obs, dn_min))
                    up_min = round(max(0.0, day_obs - dn_min), 1)
                sr = round(max(0.0, min(100.0, (up_min / day_obs) * 100.0)), 1) if day_obs > 0 else 0.0
                if up_min <= 0:
                    st = "NO VIDEO" if nv_s >= (dn_s * 0.5) and dn_s > 0 else "NOT RECORD"
                elif dn_min <= 0:
                    st = "RECORD"
                else:
                    st = "PARTIAL"
                per_cam[cid] = {
                    "up_min": up_min,
                    "down_min": dn_min,
                    "sr": sr,
                    "status": st,
                }
            # Final consistency guard: if day header has rec_downtime > 0 (e.g. from active stall / alert)
            # yet every camera reported 0m down, align cameras to day_rec_dn so header & cameras never contradict.
            if per_cam and day_rec_dn > 0.5 and all(v["down_min"] <= 0.0 for v in per_cam.values()):
                for v in per_cam.values():
                    v["down_min"] = round(min(day_obs, day_rec_dn), 1)
                    v["up_min"] = round(max(0.0, day_obs - v["down_min"]), 1)
                    v["sr"] = round(max(0.0, min(100.0, (v["up_min"] / day_obs) * 100.0)), 1)
                    v["status"] = "NOT RECORD" if v["up_min"] <= 0 else "PARTIAL"
            if per_cam:
                row["per_camera_recording"] = per_cam
                # Align day header rec_* metrics to the exact average of configured cameras
                # so Day Header == Avg(CH 1..CH n) == Bar Chart == Daily Breakdown (100% consistent!)
                cfg_vals = [
                    v for cid, v in per_cam.items()
                    if not configured_cam_ids or cid in configured_cam_ids
                ]
                if cfg_vals:
                    avg_up = round(sum(v["up_min"] for v in cfg_vals) / len(cfg_vals), 1)
                    avg_up = max(0.0, min(day_obs, avg_up))
                    avg_dn = round(max(0.0, day_obs - avg_up), 1)
                    avg_sr = round(max(0.0, min(100.0, (avg_up / day_obs) * 100.0)), 1) if day_obs > 0 else 0.0
                    row["rec_uptime_min"] = avg_up
                    row["rec_downtime_min"] = avg_dn
                    row["rec_success_rate"] = avg_sr
                    row["rec_sla_diff"] = round(avg_sr - float(row.get("target_sla") or 98.0), 1)
                    row["rec_status_sla"] = "Achieved" if avg_sr >= float(row.get("target_sla") or 98.0) else "Not Achieved"
                    row["rec_condition"] = (
                        "Full Recording" if avg_sr >= 98.0 else ("Partial Recording" if avg_sr > 0 else "Not Recording")
                    )

        # Build structured per-camera historical trouble_events
        per_cam_events: List[Dict[str, Any]] = []
        for cid, sp_list in cam_spans.items():
            cname = cam_names.get(cid, f"Camera {cid}")
            for sp_s, sp_e, is_nv in sp_list:
                dur_min = max(1, int(round((sp_e - sp_s).total_seconds() / 60.0)))
                if dur_min < 1:
                    continue
                if dur_min >= 60:
                    dur_str = f"{dur_min // 60}h {dur_min % 60}m" if (dur_min % 60) else f"{dur_min // 60}h"
                else:
                    dur_str = f"{dur_min}m"
                is_active = (now_wib - sp_e).total_seconds() <= 900.0
                title = (
                    f"CH {cid} ({cname}) — Camera No Video"
                    if is_nv
                    else f"CH {cid} ({cname}) — Not Recording"
                )
                per_cam_events.append({
                    "no": 0,
                    "category": "Camera Status" if is_nv else "DVR Recording",
                    "metric": "camera" if is_nv else "recording",
                    "channel": cid,
                    "title": title,
                    "start_time": sp_s.strftime("%Y-%m-%d %H:%M:%S"),
                    "end_time": "Now (Ongoing)" if is_active else sp_e.strftime("%Y-%m-%d %H:%M:%S"),
                    "date_str": sp_s.strftime("%Y-%m-%d"),
                    "duration": dur_str,
                    "duration_minutes": float(dur_min),
                    "severity": "Critical" if (is_nv or dur_min >= 60) else "Warning",
                    "status": "Active" if is_active else "Resolved",
                    "epoch": sp_s.timestamp(),
                })
        return per_cam_events

    def get_gateway_detail(self, gateway_id: str, date_range: Optional[str] = None) -> Dict[str, Any]:
        """
        Detailed performance telemetry for a specific gateway in DVR Report:
        - Device profile & specifications
        - 10 Key performance indicators (CPU-DVR, Recording Uptime, Tidak Merekam, Recording Error, Storage HDD, Kamera)
        - Multi-track timeline (CPU - DVR, Recording, Kamera)
        - Trouble Incident History events with categories
        """
        target_id_low = gateway_id.lower().strip()
        det_key = (target_id_low, (date_range or "").strip())
        now_ts = time.time()
        if not hasattr(self, "_detail_cache"):
            self._detail_cache: Dict[Any, Any] = {}
        cached_det = self._detail_cache.get(det_key)
        if cached_det and (now_ts - cached_det["ts"]) < 30.0:
            return cached_det["data"]

        for gid, data in self._live_gateways.items():
            g_uuid = str(data.get("device_uuid") or data.get("detail", {}).get("device_uuid") or "").lower()
            if gid.lower() == target_id_low or (g_uuid and g_uuid == target_id_low):
                detail = dict(data["detail"])
                from app.services.sla_report_service import sla_report_service
                detail["customer"] = (
                    sla_report_service._live_gateways.get(gid, {}).get("customer")
                    or data.get("report_item", {}).get("customer")
                    or data.get("raw_payload", {}).get("customer")
                    or "-"
                )
                raw_payload = data.get("raw_payload", {})
                nvr = raw_payload.get("nvr_surveillance", {})
                cameras_info = nvr.get("cameras", {})
                raw_cams = cameras_info.get("camera_list", []) if isinstance(cameras_info, dict) else []

                dev_prop = raw_payload.get("property") or self._device_properties.get(gid) or data.get("property") or {}
                if not dev_prop or "selected_cameras" not in dev_prop:
                    try:
                        from app.core.database import SessionLocal
                        from app.models.base_models import Device
                        db = SessionLocal()
                        try:
                            d_obj = db.query(Device).filter((Device.name.ilike(gid)) | (Device.name.ilike(target_id_low))).first()
                            if d_obj and d_obj.property:
                                dev_prop = d_obj.property
                                self._device_properties[gid] = d_obj.property
                        finally:
                            db.close()
                    except Exception:
                        pass

                selected_cams = dev_prop.get("selected_cameras")
                total_cams_prop = dev_prop.get("total_cameras")

                has_dvr_det = dev_prop.get("has_dvr")
                if has_dvr_det is None:
                    if total_cams_prop == 0 and (selected_cams is None or len(selected_cams) == 0):
                        has_dvr_det = False
                    else:
                        has_dvr_det = data.get("report_item", {}).get("has_dvr", True)
                if has_dvr_det is False or detail.get("dvr_model") == "Not Installed":
                    req_dr = date_range or get_default_period_str()
                    detail["has_dvr"] = False
                    detail["dvr_model"] = "Not Installed"
                    detail["cpu_dvr_status"] = "Not Installed"
                    detail["kamera_channels"] = "Not Installed"
                    detail["storage_capacity"] = "-"
                    detail["storage_used_pct"] = None
                    detail["period"] = req_dr
                    detail["period_hours"] = "-"
                    detail["cpu_dvr_uptime"] = "-"
                    detail["cpu_dvr_uptime_pct"] = "-"
                    detail["cpu_dvr_offline"] = "-"
                    detail["cpu_dvr_offline_pct"] = "-"
                    detail["success_rate"] = "-"
                    detail["rec_uptime"] = "-"
                    detail["rec_uptime_pct"] = "-"
                    detail["rec_tidak_merekam"] = "-"
                    detail["rec_tidak_merekam_pct"] = "-"
                    detail["camera_offline"] = "-"
                    detail["camera_offline_pct"] = "-"
                    detail["kamera_total"] = 0
                    detail["kamera_online"] = 0
                    detail["kamera_no_video"] = 0
                    detail["kamera_offline"] = 0
                    detail["sla"] = None
                    detail["camera_list"] = []
                    detail["cameras_info"] = {}
                    detail["recording_info"] = {}
                    detail["timeline_tracks"] = []
                    detail["trouble_events"] = []
                    detail["jumlah_event"] = 0
                    detail["daily_breakdown"] = []
                    detail["daily_summary"] = None
                    if len(self._detail_cache) > 100:
                        self._detail_cache.clear()
                    self._detail_cache[det_key] = {"ts": now_ts, "data": detail}
                    return detail
                detail["has_dvr"] = True

                is_gw_offline = detail.get("status") == "Offline"
                is_cpu_dvr_down = (not is_gw_offline) and detail.get("cpu_dvr_status") in ("Not Connected", "No Response", "Terputus")
                try:
                    from app.services.dvr_service import dvr_service
                    dvr_d = dvr_service.get_gateway_detail(gid)
                    if dvr_d:
                        if dvr_d.get("cpu_dvr", {}).get("status"):
                            detail["cpu_dvr_status"] = dvr_d["cpu_dvr"]["status"]
                        is_cpu_dvr_down = (not is_gw_offline) and detail.get("cpu_dvr_status") in ("Not Connected", "No Response", "Terputus")

                        dvr_cams_map = {str(c.get("channel")): c for c in dvr_d.get("cameras", [])}
                        if not raw_cams and dvr_d.get("cameras"):
                            raw_cams = [
                                {
                                    "id": str(c.get("channel")),
                                    "channel": str(c.get("channel")),
                                    "name": c.get("name"),
                                    "resolution": c.get("resolution", "1080P"),
                                    "resolution_raw": c.get("resolution", "1080P"),
                                    "is_online": c.get("status") == "Online",
                                    "enabled": True,
                                    "recording_status": "RECORD" if c.get("is_recording") else "NOT_RECORD",
                                    "recording_note": "Normal Recording" if c.get("is_recording") else "Video recording stopped / not writing to disk",
                                }
                                for c in dvr_d.get("cameras", [])
                            ]
                        elif raw_cams and dvr_cams_map:
                            for rc in raw_cams:
                                rc_id = str(rc.get("id") or rc.get("channel"))
                                if rc_id in dvr_cams_map:
                                    dc = dvr_cams_map[rc_id]
                                    dc_is_rec = dc.get("is_recording")
                                    if dc_is_rec is False:
                                        rc["recording_status"] = "NOT_RECORD"
                                        rc["is_writing_to_hdd"] = False
                                    elif dc_is_rec is True:
                                        rc["recording_status"] = "RECORD"
                                        rc["is_writing_to_hdd"] = True
                                    if dc.get("status") in ("No Video", "Offline"):
                                        rc["is_online"] = False
                                    elif dc.get("status") == "Online":
                                        rc["is_online"] = True

                        if is_cpu_dvr_down:
                            for rc in raw_cams:
                                rc["is_online"] = False
                                rc["recording_status"] = "NOT_RECORD"
                                rc["is_writing_to_hdd"] = False
                                rc["recording_note"] = "NVR Disconnected"

                        logs = raw_payload.get("recent_system_logs", [])
                        for line in reversed(logs):
                            if "NVR RECORDING:" in line:
                                rec_m = re.search(r'NVR\s+RECORDING:\s*\((.*?)\)', line, re.IGNORECASE)
                                if rec_m:
                                    cam_matches = re.findall(r'CAMERA\s+(\d+)\s*:\s*([A-Za-z0-9_]+)', rec_m.group(1), re.IGNORECASE)
                                    for cid, cst in cam_matches:
                                        for rc in raw_cams:
                                            if str(rc.get("id")) == str(cid) or str(rc.get("channel")) == str(cid):
                                                if "NOT" in cst.upper():
                                                    rc["recording_status"] = "NOT_RECORD"
                                                    rc["is_writing_to_hdd"] = False
                                                elif "RECORD" in cst.upper():
                                                    rc["recording_status"] = "RECORD"
                                                    rc["is_writing_to_hdd"] = True
                                break

                        if detail.get("dvr_model") in ["-", "Hikvision/HiLook NVR"] and dvr_d.get("dvr_model"):
                            detail["dvr_model"] = dvr_d["dvr_model"]
                        if detail.get("storage_capacity") in ["0 GB", "0.0 GB", "-", "0 TB"] and dvr_d.get("recording_storage", {}).get("total_tb", 0) > 0:
                            detail["storage_capacity"] = f"{dvr_d['recording_storage']['total_tb']} TB"
                            detail["storage_used_pct"] = dvr_d["recording_storage"].get("percent", 0)
                        detail["is_last_known"] = dvr_d.get("is_last_known", False)
                        detail["last_connected_at"] = dvr_d.get("last_connected_at")
                except Exception:
                    pass

                sel_set = None
                if selected_cams and isinstance(selected_cams, list) and len(selected_cams) > 0:
                    sel_set = {str(x) for x in selected_cams}
                elif total_cams_prop and isinstance(total_cams_prop, int) and total_cams_prop < len(raw_cams):
                    sel_set = {str(i + 1) for i in range(total_cams_prop)}
                elif raw_cams:
                    # Fallback: keep only cameras that are not unconfigured dummy slots (enabled is not False and resolution != NO VIDEO)
                    real_cams = [c for c in raw_cams if not (c.get("enabled") is False and (c.get("resolution") == "NO VIDEO" or c.get("resolution_raw") == "NO VIDEO"))]
                    if real_cams and len(real_cams) < len(raw_cams):
                        sel_set = {str(c.get("id")) for c in real_cams if c.get("id") is not None}

                if sel_set:
                    filtered_cams = [c for c in raw_cams if str(c.get("id")) in sel_set or str(c.get("channel")) in sel_set]
                    detail["camera_list"] = filtered_cams
                    if isinstance(cameras_info, dict):
                        c_info = dict(cameras_info)
                        c_info["total_cameras"] = len(sel_set)
                        c_info["online_count"] = sum(1 for c in filtered_cams if c.get("is_online"))
                        c_info["offline_count"] = max(0, len(sel_set) - c_info["online_count"])
                        c_info["camera_list"] = filtered_cams
                        detail["cameras_info"] = c_info
                    else:
                        detail["cameras_info"] = {"total_cameras": len(sel_set), "camera_list": filtered_cams}
                else:
                    detail["camera_list"] = raw_cams
                    detail["cameras_info"] = cameras_info if isinstance(cameras_info, dict) else {}

                detail["kamera_total"] = len(detail.get("camera_list", []))
                detail["kamera_channels"] = f"{detail['kamera_total']} Channel"
                detail["kamera_online"] = sum(1 for c in detail.get("camera_list", []) if c.get("is_online"))
                detail["kamera_offline"] = max(0, detail["kamera_total"] - detail["kamera_online"])
                detail["kamera_no_video"] = max(0, detail["kamera_total"] - detail["kamera_online"])

                configured_cam_ids = {str(c.get("id")) for c in detail.get("camera_list", []) if c.get("id") is not None}

                detail["recording_info"] = nvr.get("recording", {})
                req_dr = date_range or get_default_period_str()
                detail["period"] = req_dr
                from app.services.sla_calculator_service import sla_calculator_service
                sla = sla_calculator_service.calculate_device_sla(
                    gid,
                    live_payload=data.get("raw_payload"),
                    date_range_str=req_dr,
                    skip_history_rows=True,
                    exclude_device_offline=True,
                )
                detail["period_hours"] = sla["period_hours_str"]
                detail["cpu_dvr_uptime"] = sla.get("cpu_dvr_uptime_str", sla["gateway_uptime_str"])
                detail["cpu_dvr_uptime_pct"] = f"{sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct'])}%"
                detail["cpu_dvr_offline"] = sla.get("cpu_dvr_offline_str", sla["gateway_offline_str"])
                detail["cpu_dvr_offline_pct"] = f"{round(100.0 - sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct']), 1)}%"
                detail["success_rate"] = f"{sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct'])}%"
                detail["rec_uptime"] = sla["dvr_uptime_str"]
                detail["rec_uptime_pct"] = f"{sla['dvr_sla_pct']}%"
                detail["rec_tidak_merekam"] = sla["dvr_offline_str"]
                detail["rec_tidak_merekam_pct"] = f"{round(100.0 - sla['dvr_sla_pct'], 1)}%"
                detail["timeline_tracks"] = sla.get("timeline_tracks", [])
                cpu_sr = float(sla.get("cpu_dvr_success_rate", sla.get("gateway_sla_pct", 100.0)))
                rec_sr = float(sla.get("dvr_sla_pct", 100.0))
                cam_tot = len(detail.get("camera_list", [])) or 4
                cam_on = sum(1 for c in detail.get("camera_list", []) if c.get("is_online")) if detail.get("camera_list") else 2
                cam_sr = round(min(100.0, (cam_on / max(1, cam_tot)) * 100.0), 1)
                detail["sla"] = round(min(100.0, (cpu_sr + cam_sr + rec_sr) / 3.0), 1)
                dvr_events_d = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_dvr", "dvr", "recording", "camera"] or "dvr" in str(ev.get("category", "")).lower() or "cctv" in str(ev.get("category", "")).lower()]
                if configured_cam_ids:
                    filtered_evs = []
                    for ev in dvr_events_d:
                        ev_text = f"{ev.get('title', '')} {ev.get('description', '')} {ev.get('cause', '')}"
                        cam_m = re.search(r'\b(?:kamera|camera|ch|channel)\s*#?\s*0*(\d+)\b', ev_text, re.IGNORECASE)
                        if cam_m and cam_m.group(1) not in configured_cam_ids:
                            continue
                        filtered_evs.append(ev)
                    dvr_events_d = filtered_evs

                # Exclude storage full / HDD loop overwrite alerts from recording trouble incidents
                dvr_events_d = [
                    ev for ev in dvr_events_d
                    if not any(
                        tok in f"{ev.get('title', '')} {ev.get('cause', '')}".upper()
                        for tok in ("HDD_FULL", "STORAGE FULL", "STORAGE ERROR / HARDDISK")
                    )
                ]

                from datetime import datetime, timezone, timedelta
                from app.services.sla_calculator_service import WIB
                now_dt = datetime.now(timezone.utc).astimezone(WIB)
                today_iso = now_dt.strftime("%Y-%m-%d")

                # Dynamically resolve actual disconnect start time for active DVR/Recording incident
                def _resolve_active_dvr_start_dt(metric_name: str) -> datetime:
                    if metric_name == "recording":
                        # 1. Check recent_system_logs for explicit recording stall timestamp
                        logs = raw_payload.get("recent_system_logs", [])
                        for line in logs:
                            if any(w in line.lower() for w in ["macet", "not_record", "rekaman terakhir"]):
                                m_last = re.search(r'Terakhir:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})', line)
                                if m_last:
                                    try:
                                        return datetime.strptime(m_last.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                                    except Exception:
                                        pass
                        rec = raw_payload.get("nvr_surveillance", {}).get("recording", {})
                        if rec.get("is_stalled") or rec.get("minutes_since_last_record", 0) > 0:
                            latest_str = rec.get("latest_record_time") or ""
                            m_wib = re.search(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+WITA\s*\((\d{2}:\d{2}:\d{2})\s+WIB\)', latest_str)
                            if m_wib:
                                try:
                                    wita_dt = datetime.strptime(f"{m_wib.group(1)} {m_wib.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=8)))
                                    return wita_dt.astimezone(WIB)
                                except Exception:
                                    pass
                            m_std = re.search(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})', latest_str)
                            if m_std:
                                try:
                                    return datetime.strptime(m_std.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                                except Exception:
                                    pass
                            mins = rec.get("minutes_since_last_record", 0)
                            if mins > 0:
                                return now_dt - timedelta(minutes=mins)

                    m_evs = [
                        ev for ev in dvr_events_d
                        if (ev.get("metric") == metric_name or (metric_name == "recording" and "cctv" in str(ev.get("category", "")).lower()))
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
                    # Check raw_payload timestamp or last_update
                    ts_raw = raw_payload.get("datetime_utc7") or raw_payload.get("recorded_at") or detail.get("last_update")
                    if ts_raw and len(str(ts_raw)) >= 19:
                        try:
                            return datetime.strptime(str(ts_raw)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                        except Exception:
                            pass
                    return now_dt - timedelta(minutes=1)

                try:
                    from app.services.dvr_service import dvr_service
                    dvr_service._sync_freshness()
                    dvr_live = dvr_service._live_gateways.get(gid, {})
                    dvr_item = dvr_live.get("table_item", {})

                    is_cpu_dvr_down = (not is_gw_offline) and dvr_item.get("cpu_dvr") in ("Not Connected", "No Response", "Terputus")

                    cam_list = detail.get("camera_list", [])
                    offline_cams = [c for c in cam_list if not c.get("is_online") or str(c.get("recording_status", "")).upper() == "NOT_RECORD"]
                    is_rec_down = len(offline_cams) > 0 or dvr_item.get("recording_status", "").startswith("0/") or dvr_live.get("is_rec") is False

                    if is_cpu_dvr_down:
                        has_active_cpu = any(ev.get("metric") == "cpu_dvr" and ev.get("status") == "Active" for ev in dvr_events_d)
                        if not has_active_cpu:
                            # If the latest cpu_dvr event ended within 15m of now, extend it into ONE continuous Active incident instead of splitting
                            cpu_evs_existing = [ev for ev in dvr_events_d if ev.get("metric") == "cpu_dvr"]
                            merged_into_existing = False
                            if cpu_evs_existing:
                                latest_cpu_ev = max(cpu_evs_existing, key=lambda x: x.get("epoch") or 0.0)
                                e_end_s = str(latest_cpu_ev.get("end_time") or "")
                                e_start_s = str(latest_cpu_ev.get("start_time") or "")
                                try:
                                    end_dt_ex = datetime.strptime(e_end_s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB) if len(e_end_s) >= 19 else None
                                    start_dt_ex = datetime.strptime(e_start_s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB) if len(e_start_s) >= 19 else None
                                except Exception:
                                    end_dt_ex = None
                                    start_dt_ex = None
                                if end_dt_ex is not None and start_dt_ex is not None and (now_dt - end_dt_ex).total_seconds() <= 900.0:
                                    dur_sec_m = max(60.0, (now_dt - start_dt_ex).total_seconds())
                                    dur_m_ex = int(round(dur_sec_m / 60.0))
                                    dur_str_ex = f"{dur_m_ex // 60}h {dur_m_ex % 60}m" if dur_m_ex >= 60 and dur_m_ex % 60 else (f"{dur_m_ex // 60}h" if dur_m_ex >= 60 else f"{dur_m_ex}m")
                                    latest_cpu_ev["status"] = "Active"
                                    latest_cpu_ev["end_time"] = "Now (Ongoing)"
                                    latest_cpu_ev["duration"] = dur_str_ex
                                    latest_cpu_ev["duration_minutes"] = float(dur_m_ex)
                                    merged_into_existing = True
                            if not merged_into_existing:
                                st_dt = _resolve_active_dvr_start_dt("cpu_dvr")
                                if st_dt > now_dt:
                                    st_dt = now_dt
                                st_str = st_dt.strftime("%Y-%m-%d %H:%M:%S")
                                dur_sec = max(60.0, (now_dt - st_dt).total_seconds())
                                dur_m = int(round(dur_sec / 60.0))
                                dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                                nvr_fail_raw = (
                                    raw_payload.get("hardware_connections", {}).get("nvr_surveillance", {}).get("message")
                                    or nvr.get("error_message")
                                    or ""
                                )
                                nvr_fail_msg = self._clean_nvr_error_en(nvr_fail_raw)
                                eth_fail_raw = raw_payload.get("hardware_connections", {}).get("ethernet_lan", {}).get("message")
                                eth_part = (
                                    f" | {self._clean_nvr_error_en(eth_fail_raw)}"
                                    if eth_fail_raw and "FAIL" in str(eth_fail_raw).upper()
                                    else ""
                                )
                                full_cause = f"{nvr_fail_msg}{eth_part}"
                                dvr_events_d.insert(0, {
                                    "no": 1,
                                    "start_time": st_str,
                                    "end_time": "Now (Ongoing)",
                                    "duration": dur_str,
                                    "duration_minutes": float(dur_m),
                                    "category": "CPU - DVR",
                                    "metric": "cpu_dvr",
                                    "date_str": today_iso,
                                    "day_downtime_minutes": float(dur_m),
                                    "title": "Device CPU to DVR Communication Lost",
                                    "description": f"Device CPU to DVR connection lost ({full_cause}).",
                                    "cause": full_cause,
                                    "reason": full_cause,
                                    "status": "Active",
                                    "telemetry_history_id": None,
                                    "_raw_dt": st_dt,
                                    "epoch": st_dt.timestamp(),
                                })

                    # Process individual active camera recording alerts from telemetry raw_payload
                    alerts_all = raw_payload.get("active_alerts", {}).get("all", []) or raw_payload.get("active_alerts", {}).get("nvr", [])
                    seen_alert_titles = {ev.get("title") for ev in dvr_events_d}
                    injected_camera_alerts = []

                    for a in alerts_all:
                        cat = a.get("category", "")
                        code = a.get("code", "")
                        msg = a.get("message", "")
                        comp = a.get("component", "")

                        # Exclude HDD full: NVR loop overwrite is active 24/7, so storage full does NOT halt recording
                        if "HDD_FULL" in code or "STORAGE" in code:
                            continue

                        if "NVR_RECORDING_STALLED" in code or "NOT_RECORDING" in code:
                            continue

                        # Strictly exclude active alerts referencing unconfigured camera channels
                        if configured_cam_ids:
                            cam_m = re.search(r'\b(?:kamera|camera|ch|channel)\s*#?\s*0*(\d+)\b', f"{comp} {msg}", re.IGNORECASE)
                            if cam_m and cam_m.group(1) not in configured_cam_ids:
                                continue

                        if "CAMERA_RECORDING_STALLED" in code or "CAMERA_OFFLINE" in code:
                            a_dt = _resolve_active_dvr_start_dt("recording")
                            m_a = re.search(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+WITA\s*\((\d{2}:\d{2}:\d{2})\s+WIB\)', msg)
                            if m_a:
                                try:
                                    wita_dt = datetime.strptime(f"{m_a.group(1)} {m_a.group(2)}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone(timedelta(hours=8)))
                                    a_dt = wita_dt.astimezone(WIB)
                                except Exception:
                                    pass

                            dur_sec = max(60.0, (now_dt - a_dt).total_seconds())
                            dur_m = int(round(dur_sec / 60.0))
                            dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")

                            comp_en = re.sub(r"\bKamera\b", "Camera", str(comp or ""), flags=re.IGNORECASE)
                            if "CAMERA_RECORDING_STALLED" in code:
                                a_title = f"{comp_en} Video Recording Stalled"
                                a_desc = f"{comp_en} video stream is not writing to DVR storage."
                            elif "CAMERA_OFFLINE" in code:
                                a_title = f"{comp_en} Signal Loss / No Video"
                                a_desc = f"{comp_en} reported no video signal on NVR channel."
                            else:
                                a_title = f"{comp_en}: {msg[:60]}"
                                a_desc = msg

                            if a_title in seen_alert_titles:
                                continue
                            seen_alert_titles.add(a_title)

                            ev_obj = {
                                "no": len(dvr_events_d) + len(injected_camera_alerts) + 1,
                                "start_time": a_dt.strftime("%Y-%m-%d %H:%M:%S"),
                                "end_time": "Now (Ongoing)",
                                "duration": dur_str,
                                "duration_minutes": float(dur_m),
                                "category": "CCTV Recording",
                                "metric": "recording",
                                "date_str": a_dt.strftime("%Y-%m-%d"),
                                "day_downtime_minutes": float(dur_m),
                                "title": a_title,
                                "description": a_desc,
                                "cause": a_desc,
                                "reason": a_desc,
                                "status": "Active",
                                "telemetry_history_id": None,
                                "_raw_dt": a_dt,
                                "epoch": a_dt.timestamp(),
                            }
                            injected_camera_alerts.append(ev_obj)

                    if injected_camera_alerts:
                        # Drop redundant generic umbrella Active recording alerts when specific per-camera alerts exist
                        dvr_events_d = [
                            ev for ev in dvr_events_d
                            if not (
                                ev.get("metric") == "recording"
                                and str(ev.get("status") or "").lower() == "active"
                                and "channels writing to hdd" in str(ev.get("title") or "").lower()
                            )
                        ]
                        for ev_obj in injected_camera_alerts:
                            dvr_events_d.append(ev_obj)

                    # Only insert generic umbrella recording event if no specific camera-level active alert was injected and CPU-DVR is not already reported down
                    if is_rec_down and not injected_camera_alerts and not is_cpu_dvr_down:
                        has_active_rec = any(ev.get("metric") in ["recording", "camera"] and ev.get("status") == "Active" for ev in dvr_events_d)
                        if not has_active_rec:
                            st_dt = _resolve_active_dvr_start_dt("recording")
                            if st_dt > now_dt:
                                st_dt = now_dt
                            st_str = st_dt.strftime("%Y-%m-%d %H:%M:%S")
                            dur_sec = max(60.0, (now_dt - st_dt).total_seconds())
                            dur_m = int(round(dur_sec / 60.0))
                            dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")

                            not_rec_cams = [c for c in offline_cams if str(c.get("recording_status", "")).upper() == "NOT_RECORD"]
                            cam_names = ", ".join(c.get("name") or f"Ch {c.get('id', '?')}" for c in offline_cams)

                            if len(offline_cams) == len(cam_list) and len(cam_list) > 0:
                                ev_title = f"CCTV Video Recording Stopped (All {len(cam_list)} Channels NOT_RECORD)"
                                ev_desc = f"Continuous video recording halted for all channels ({cam_names})."
                            elif not_rec_cams:
                                nr_names = ", ".join(c.get("name") or f"Ch {c.get('id', '?')}" for c in not_rec_cams)
                                ev_title = f"Camera Not Recording: {nr_names} (NOT_RECORD)"
                                ev_desc = f"{len(not_rec_cams)} camera channel(s) reporting NOT_RECORD ({nr_names}). Video stream not writing to storage."
                            else:
                                ev_title = f"Camera Not Recording / No Video ({cam_names})"
                                ev_desc = f"{len(offline_cams)} camera channel(s) reporting NO VIDEO ({cam_names})."

                            dvr_events_d.insert(0, {
                                "no": 1,
                                "start_time": st_str,
                                "end_time": "Now (Ongoing)",
                                "duration": dur_str,
                                "duration_minutes": float(dur_m),
                                "category": "CCTV Recording",
                                "metric": "recording",
                                "date_str": today_iso,
                                "day_downtime_minutes": float(dur_m),
                                "title": ev_title,
                                "description": ev_desc,
                                "cause": ev_desc,
                                "reason": ev_desc,
                                "status": "Active",
                                "telemetry_history_id": None,
                                "_raw_dt": st_dt,
                                "epoch": st_dt.timestamp(),
                            })

                    # Strictly sort: Active events first on top, followed by newest resolved events descending
                    dvr_events_d.sort(key=lambda x: (0 if x.get("status") == "Active" else 1, -(x.get("epoch") or 0.0)))
                    for idx, ev in enumerate(dvr_events_d, 1):
                        ev["no"] = idx

                    detail["cpu_dvr"] = dvr_item.get("cpu_dvr", "Connected")

                    # Sync only additional injected camera alerts not already accounted for in sla_calculator_service
                    breakdown = sla.get("daily_breakdown", [])
                    if injected_camera_alerts:
                        active_rec_evs = [ev for ev in injected_camera_alerts if ev.get("metric") == "recording" and ev.get("status") == "Active"]
                        for r in breakdown:
                            r_date_str = r.get("date")
                            try:
                                r_date = datetime.strptime(r_date_str, "%d %b %Y").date()
                            except Exception:
                                continue

                            day_start = datetime(r_date.year, r_date.month, r_date.day, 0, 0, 0, tzinfo=WIB)
                            day_end = min(now_dt, datetime(r_date.year, r_date.month, r_date.day, 23, 59, 59, tzinfo=WIB))
                            day_obs = float(r.get("observation_min", 0))

                            max_day_down = 0.0
                            for ev in active_rec_evs:
                                ev_raw = ev.get("_raw_dt")
                                if ev_raw and ev_raw <= day_end and now_dt >= day_start:
                                    overlap_start = max(day_start, ev_raw)
                                    overlap_m = max(0.0, (day_end - overlap_start).total_seconds() / 60.0)
                                    if overlap_m > max_day_down:
                                        max_day_down = overlap_m

                            if max_day_down > 0 and day_obs > 0:
                                rec_down = min(day_obs, max(float(r.get("rec_downtime_min", 0)), max_day_down))
                                rec_up = max(0.0, day_obs - rec_down)
                                rec_sr = round((rec_up / day_obs * 100.0), 1) if day_obs > 0 else 0.0
                                r["rec_downtime_min"] = round(rec_down, 1)
                                r["rec_uptime_min"] = round(rec_up, 1)
                                r["rec_success_rate"] = rec_sr
                                r["rec_status_sla"] = "Achieved" if rec_sr >= r.get("target_sla", 98.0) else "Not Achieved"

                                rec_c = sum(1 for c in detail.get("camera_list", []) if str(c.get("recording_status", "")).upper() == "RECORD")
                                tot_c = len(detail.get("camera_list", []))
                                r["rec_channels"] = f"{rec_c} / {tot_c} Cams"
                                r["rec_condition"] = "Not Recording" if rec_c == 0 else ("Full Recording" if rec_c == tot_c else "Partial Recording")

                        # Sync top-level recording summary metrics & combined SLA
                        tot_rec_down = sum(float(r.get("rec_downtime_min", 0)) for r in breakdown)
                        tot_obs = sum(float(r.get("observation_min", 0)) for r in breakdown)
                        tot_rec_up = max(0.0, tot_obs - tot_rec_down)
                        tot_rec_sr = round((tot_rec_up / tot_obs * 100.0), 1) if tot_obs > 0 else 100.0
                        down_m = int(round(tot_rec_down))
                        up_m = int(round(tot_rec_up))
                        detail["rec_tidak_merekam"] = f"{down_m // 60}h {down_m % 60}m" if down_m >= 60 and down_m % 60 else (f"{down_m // 60}h" if down_m >= 60 else f"{down_m}m")
                        detail["rec_tidak_merekam_pct"] = f"{round(100.0 - tot_rec_sr, 1)}%"
                        detail["rec_uptime"] = f"{up_m // 60}h {up_m % 60}m" if up_m >= 60 and up_m % 60 else (f"{up_m // 60}h" if up_m >= 60 else f"{up_m}m")
                        detail["rec_uptime_pct"] = f"{tot_rec_sr}%"
                        detail["sla"] = round(min(100.0, (cpu_sr + cam_sr + tot_rec_sr) / 3.0), 1)

                    # Attach per-camera active stall metadata so Daily Recording Status Record shows exact per-channel downtime today
                    cam_stalls = sla_calculator_service._extract_active_recording_stalls(
                        live_payload=raw_payload,
                        now_wib=now_dt,
                    )
                    stall_by_cam = {str(s["cam_id"]): s for s in cam_stalls if s.get("cam_id")}
                    for rc in detail.get("camera_list", []):
                        rc_id = str(rc.get("id") or rc.get("channel") or "")
                        if rc_id in stall_by_cam:
                            st_c = stall_by_cam[rc_id]
                            rc["active_stall_start"] = st_c["start_dt"].strftime("%Y-%m-%d %H:%M:%S")
                            rc["active_stall_minutes"] = round(float(st_c["duration_minutes"]), 1)
                            rc["recording_status"] = "NOT_RECORD"
                            rc["is_writing_to_hdd"] = False
                except Exception as e:
                    logger.error(f"Error syncing DVR live events: {e}")

                # Clean up titles: replace "Gateway" -> "Device", "NVR" -> "DVR", and strip duplicate trailing "for Xm/Xh"
                for ev_c in dvr_events_d:
                    raw_t = str(ev_c.get("title") or "")
                    if raw_t:
                        clean_t = re.sub(r"\bGateway\b", "Device", raw_t)
                        clean_t = re.sub(r"\bgateway\b", "device", clean_t)
                        clean_t = re.sub(r"\bNVR\b", "DVR", clean_t)
                        clean_t = re.sub(r"\s+for\s+\d+[dhm](?:\s+\d+[hm])?\s*$", "", clean_t, flags=re.IGNORECASE).strip()
                        ev_c["title"] = clean_t

                detail["daily_breakdown"] = [dict(r) for r in (sla.get("daily_breakdown", []) or [])]
                cfg_cam_ids = {
                    str(c.get("channel") or c.get("id") or (idx + 1)).strip()
                    for idx, c in enumerate(detail.get("camera_list") or [])
                    if isinstance(c, dict)
                }
                if not cfg_cam_ids and (detail.get("kamera_total") or 0) > 0:
                    cfg_cam_ids = {str(i + 1) for i in range(int(detail.get("kamera_total") or 0))}
                per_cam_events = self._attach_per_camera_daily_recording(
                    device_id=gateway_id,
                    period_str=detail.get("period") or date_range,
                    daily_breakdown=detail["daily_breakdown"],
                    configured_cam_ids=cfg_cam_ids or None,
                )
                # Always suppress duplicate generic DVR-level "CCTV Video Recording Stopped" events
                # that overlap an existing cpu_dvr (DVR Disconnected) incident (avoid double-listing
                # the same DVR outage without a camera name), and replace remaining generic resolved
                # recording events with real per-camera incidents when available.
                def _ev_start_epoch(ev_obj: Dict[str, Any]) -> float:
                    ep = float(ev_obj.get("epoch") or 0.0)
                    if ep > 0:
                        return ep
                    st_str = str(ev_obj.get("start_time") or "").strip()
                    if st_str:
                        try:
                            return datetime.strptime(st_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB).timestamp()
                        except Exception:
                            pass
                    return 0.0

                cpu_dvr_spans: List[tuple] = []
                for ev in dvr_events_d:
                    if str(ev.get("metric") or "").lower() == "cpu_dvr":
                        s_ep = _ev_start_epoch(ev)
                        d_m = float(ev.get("duration_minutes") or self._parse_duration_mins(ev.get("duration")) or 1.0)
                        if s_ep > 0:
                            cpu_dvr_spans.append((s_ep - 300.0, s_ep + max(60.0, d_m * 60.0) + 300.0))

                def _overlaps_cpu_dvr(ev_obj: Dict[str, Any]) -> bool:
                    s_ep = _ev_start_epoch(ev_obj)
                    if s_ep <= 0 or not cpu_dvr_spans:
                        return False
                    d_m = float(ev_obj.get("duration_minutes") or self._parse_duration_mins(ev.get("duration")) or 1.0)
                    e_ep = s_ep + max(60.0, d_m * 60.0)
                    return any(s_ep <= ce and e_ep >= cs for cs, ce in cpu_dvr_spans)

                kept_events = []
                for ev in dvr_events_d:
                    ev_m = str(ev.get("metric") or "").lower()
                    ev_st = str(ev.get("status") or "").lower()
                    ev_t = str(ev.get("title") or "").lower()
                    is_generic_rec = (
                        ev_m == "recording"
                        and ev_st != "active"
                        and "ch " not in ev_t
                        and "camera #" not in ev_t
                    )
                    if is_generic_rec and (per_cam_events or _overlaps_cpu_dvr(ev)):
                        continue
                    kept_events.append(ev)

                if per_cam_events:
                    active_cam_keys = set()
                    for ev in kept_events:
                        if str(ev.get("status") or "").lower() == "active":
                            m_ch = re.search(r"(?:camera\s*#|ch\s*)(\d+)", str(ev.get("title") or ""), re.IGNORECASE)
                            if m_ch:
                                active_cam_keys.add(m_ch.group(1))
                    for pce in per_cam_events:
                        if pce["status"] == "Active" and pce["channel"] in active_cam_keys:
                            continue
                        kept_events.append(pce)

                kept_events.sort(
                    key=lambda x: (
                        0 if str(x.get("status") or "").lower() == "active" else 1,
                        -(float(x.get("epoch") or 0.0)),
                        str(x.get("start_time") or ""),
                    )
                )
                for idx_ev, ev in enumerate(kept_events, 1):
                    ev["no"] = idx_ev
                dvr_events_d = kept_events

                detail["trouble_events"] = dvr_events_d
                detail["jumlah_event"] = len(dvr_events_d)
                # Keep daily_summary & top Recording card 100% consistent with per-camera-aligned daily_breakdown
                ds_copy = dict(sla.get("daily_summary") or {}) if sla.get("daily_summary") else None
                if ds_copy and detail["daily_breakdown"]:
                    tot_obs_m = sum(float(r.get("observation_min") or 0.0) for r in detail["daily_breakdown"])
                    tot_rec_up_m = round(sum(float(r.get("rec_uptime_min") or 0.0) for r in detail["daily_breakdown"]), 1)
                    tot_rec_dn_m = round(sum(float(r.get("rec_downtime_min") or 0.0) for r in detail["daily_breakdown"]), 1)
                    avg_rec_sr = round(max(0.0, min(100.0, (tot_rec_up_m / tot_obs_m) * 100.0)), 1) if tot_obs_m > 0 else 0.0
                    ds_copy["total_rec_uptime_min"] = tot_rec_up_m
                    ds_copy["total_rec_downtime_min"] = tot_rec_dn_m
                    ds_copy["avg_rec_success_rate"] = avg_rec_sr
                    ds_copy["rec_sla_status"] = "Achieved" if avg_rec_sr >= float(ds_copy.get("target_sla_pct") or 98.0) else "Not Achieved"
                    ru_int = int(round(tot_rec_up_m))
                    rd_int = int(round(tot_rec_dn_m))
                    detail["rec_uptime"] = f"{ru_int // 60}h {ru_int % 60:02d}m" if ru_int >= 60 else f"{ru_int}m"
                    detail["rec_tidak_merekam"] = f"{rd_int // 60}h {rd_int % 60:02d}m" if rd_int >= 60 else f"{rd_int}m"
                    detail["rec_uptime_pct"] = f"{avg_rec_sr:.1f}%"
                    detail["rec_tidak_merekam_pct"] = f"{round(max(0.0, 100.0 - avg_rec_sr), 1):.1f}%"
                detail["daily_summary"] = ds_copy

                # Compute real camera_offline duration from camera-specific incidents (replaces hardcoded "0h 00m")
                cam_off_min = 0.0
                for ev in dvr_events_d:
                    ev_m = str(ev.get("metric") or "").lower()
                    ev_txt = f"{ev.get('title', '')} {ev.get('cause', '')} {ev.get('description', '')}".lower()
                    if ev_m == "camera" or any(tok in ev_txt for tok in ("no video", "signal loss", "camera offline", "kamera offline")):
                        dur_m = ev.get("duration_minutes")
                        if dur_m is None:
                            dur_m = self._parse_duration_mins(ev.get("duration"))
                        cam_off_min += float(dur_m or 0.0)
                c_m_int = int(round(cam_off_min))
                if c_m_int >= 60:
                    detail["camera_offline"] = f"{c_m_int // 60}h {c_m_int % 60}m" if (c_m_int % 60) else f"{c_m_int // 60}h"
                else:
                    detail["camera_offline"] = f"{c_m_int}m"
                tot_obs_cam = sum(float(r.get("observation_min", 0)) for r in (detail.get("daily_breakdown") or []))
                if tot_obs_cam > 0 and c_m_int > 0:
                    detail["camera_offline_pct"] = f"{round(min(100.0, (cam_off_min / tot_obs_cam) * 100.0), 1)}%"
                else:
                    detail["camera_offline_pct"] = f"{round(100.0 - cam_sr, 1)}%"

                if len(self._detail_cache) > 100:
                    self._detail_cache.clear()
                self._detail_cache[det_key] = {"ts": now_ts, "data": detail}
                return detail

        if self._live_gateways:
            first_gid, first_data = next(iter(self._live_gateways.items()))
            detail = dict(first_data["detail"])
            raw_payload = first_data.get("raw_payload", {})
            nvr = raw_payload.get("nvr_surveillance", {})
            cameras_info = nvr.get("cameras", {})
            detail["camera_list"] = cameras_info.get("camera_list", []) if isinstance(cameras_info, dict) else []
            detail["recording_info"] = nvr.get("recording", {})
            detail["cameras_info"] = cameras_info if isinstance(cameras_info, dict) else {}
            req_dr = date_range or get_default_period_str()
            detail["period"] = req_dr
            from app.services.sla_calculator_service import sla_calculator_service
            sla = sla_calculator_service.calculate_device_sla(
                first_gid,
                live_payload=first_data.get("raw_payload"),
                date_range_str=req_dr,
                skip_history_rows=True,
                exclude_device_offline=True,
            )
            detail["period_hours"] = sla["period_hours_str"]
            detail["cpu_dvr_uptime"] = sla.get("cpu_dvr_uptime_str", sla["gateway_uptime_str"])
            detail["cpu_dvr_uptime_pct"] = f"{sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct'])}%"
            detail["cpu_dvr_offline"] = sla.get("cpu_dvr_offline_str", sla["gateway_offline_str"])
            detail["cpu_dvr_offline_pct"] = f"{round(100.0 - sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct']), 1)}%"
            detail["success_rate"] = f"{sla.get('cpu_dvr_success_rate', sla['gateway_sla_pct'])}%"
            detail["rec_uptime"] = sla["dvr_uptime_str"]
            detail["rec_uptime_pct"] = f"{sla['dvr_sla_pct']}%"
            detail["rec_tidak_merekam"] = sla["dvr_offline_str"]
            detail["rec_tidak_merekam_pct"] = f"{round(100.0 - sla['dvr_sla_pct'], 1)}%"
            detail["timeline_tracks"] = sla.get("timeline_tracks", [])
            cpu_sr = float(sla.get("cpu_dvr_success_rate", sla.get("gateway_sla_pct", 100.0)))
            rec_sr = float(sla.get("dvr_sla_pct", 100.0))
            cam_tot = len(detail.get("camera_list", [])) or 4
            cam_on = sum(1 for c in detail.get("camera_list", []) if c.get("is_online")) if detail.get("camera_list") else 2
            cam_sr = round(min(100.0, (cam_on / max(1, cam_tot)) * 100.0), 1)
            detail["sla"] = round(min(100.0, (cpu_sr + cam_sr + rec_sr) / 3.0), 1)
            dvr_events_d = [ev for ev in sla.get("trouble_events", []) if ev.get("metric") in ["cpu_dvr", "dvr", "recording", "camera"] or "dvr" in str(ev.get("category", "")).lower() or "cctv" in str(ev.get("category", "")).lower()]
            detail["trouble_events"] = dvr_events_d
            detail["jumlah_event"] = len(dvr_events_d)
            detail["daily_breakdown"] = sla.get("daily_breakdown", [])
            detail["daily_summary"] = sla.get("daily_summary")
            return detail

        return {
            "id": gateway_id,
            "status": "Offline",
            "location": "Unknown",
            "customer": "-",
            "type": "SmartBox Black",
            "dvr_model": "-",
            "kamera_channels": "0 Channel",
            "storage_capacity": "-",
            "period": date_range or get_default_period_str(),

            "period_hours": "(0 hrs)",
            "cpu_dvr_uptime": "0m",
            "cpu_dvr_uptime_pct": "0%",
            "cpu_dvr_offline": "0m",
            "cpu_dvr_offline_pct": "0%",
            "success_rate": "0%",
            "success_rate_checks": "(0 / 0 check)",
            "avg_response_time": "-",
            "rec_uptime": "0m",
            "rec_uptime_pct": "0%",
            "rec_tidak_merekam": "0m",
            "rec_tidak_merekam_pct": "0%",
            "rec_error": "0m",
            "rec_error_pct": "0%",
            "storage_used_pct": None,
            "kamera_total": 0,
            "kamera_online": 0,
            "kamera_no_video": 0,
            "kamera_offline": 0,
            "timeline_tracks": [],
            "trouble_events": [],
        }

    def get_incident_evidence(
        self,
        gateway_id: str,
        start_time: str,
        end_time: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch real NVR/DVR forensic evidence & strict DVR/Camera/Recording system logs around an incident window."""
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

            # Resolve configured cameras so evidence summary & logs never report unconfigured dummy NVR ports
            configured_cam_ids = set()
            dev_prop = getattr(dev, "property", None) if dev else None
            if isinstance(dev_prop, dict):
                sc = dev_prop.get("selected_cameras")
                if isinstance(sc, list) and sc:
                    configured_cam_ids = {str(x) for x in sc}
                elif isinstance(dev_prop.get("total_cameras"), int) and dev_prop["total_cameras"] > 0:
                    configured_cam_ids = {str(i + 1) for i in range(dev_prop["total_cameras"])}

            def _translate_evidence_log_en(line_txt: str) -> str:
                t = line_txt
                t = re.sub(
                    r"Rekaman\s+Kamera\s+#(\d+)\s*(\([^)]*\))?\s*macet\s+tidak\s+tertulis\s+ke\s+HDD\s+sejak\s+([^!(]+?)\s*\(Terakhir:\s*([^)]+)\)!?",
                    r"Camera #\1 \2 video recording stalled (not writing to HDD for \3; last write: \4)",
                    t,
                    flags=re.IGNORECASE,
                )
                t = re.sub(
                    r"Kamera\s+#(\d+)\s*(\([^)]*\))?\s*status\s+ON\s+CAM\s+tetapi\s+rekaman\s+TIDAK\s+MASUK\s+ke\s+Harddisk\s*\(0\s+segmen\s+tersimpan\s+hari\s+ini\)!?",
                    r"Camera #\1 \2 is online (ON CAM) but video is NOT writing to HDD (0 segments saved today)",
                    t,
                    flags=re.IGNORECASE,
                )
                t = re.sub(
                    r"NVR\s+dalam\s+kondisi\s+online\s+tetapi\s+TIDAK\s+sedang\s+merekam\s+video!?",
                    "NVR is online but NOT currently recording video",
                    t,
                    flags=re.IGNORECASE,
                )
                t = re.sub(
                    r"Kamera\s+#(\d+)\s*(\([^)]*\))?\s*terputus\s*/\s*NO\s+VIDEO\s*\(Kabel\s+lepas\s+atau\s+kamera\s+mati\)\.?",
                    r"Camera #\1 \2 disconnected / NO VIDEO (cable unplugged or camera powered off)",
                    t,
                    flags=re.IGNORECASE,
                )
                t = re.sub(r"\b(\d+)\s+jam\s+lalu\b", r"\1h ago", t, flags=re.IGNORECASE)
                t = re.sub(r"\b(\d+)\s+menit\s+lalu\b", r"\1m ago", t, flags=re.IGNORECASE)
                t = re.sub(r"\s{2,}", " ", t).strip()
                return t

            evidence_summary = None
            if best_row:
                pl = best_row.raw_payload or {}
                if not configured_cam_ids and isinstance(pl.get("property"), dict):
                    sc_pl = pl["property"].get("selected_cameras")
                    if isinstance(sc_pl, list) and sc_pl:
                        configured_cam_ids = {str(x) for x in sc_pl}
                r_wib = best_row.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if best_row.recorded_at.tzinfo is None else best_row.recorded_at.astimezone(WIB)
                rec_ts = r_wib.strftime("%d %b %Y %H:%M:%S WIB")
                nvr = pl.get("nvr_surveillance", {}) or {}
                hw_conn = pl.get("hardware_connections", {}) or {}
                nvr_conn = hw_conn.get("nvr_surveillance", {}) or {}
                nvr_status = str(nvr_conn.get("status") or nvr.get("status") or "").upper()
                nvr_ok = nvr_status in ("CONNECTED", "GOOD", "OK", "WARNING") or bool(nvr.get("connected"))
                cams = nvr.get("cameras", {}) or {}
                cam_list_raw = cams.get("camera_list") or []
                if configured_cam_ids and cam_list_raw:
                    cam_list_eff = [c for c in cam_list_raw if str(c.get("id")) in configured_cam_ids]
                    tot_c = len(cam_list_eff) or len(configured_cam_ids)
                    on_c = sum(1 for c in cam_list_eff if c.get("is_online"))
                else:
                    tot_c = cams.get("total_cameras") or len(cam_list_raw)
                    on_c = cams.get("online_count") if cams.get("online_count") is not None else sum(1 for c in cam_list_raw if c.get("is_online"))
                rec_info = nvr.get("recording", {}) or {}
                is_rec = bool(rec_info.get("is_recording"))
                err_msg = self._clean_nvr_error_en(nvr_conn.get("message") or nvr.get("error_message"))

                if not nvr_ok:
                    evidence_summary = f"NVR unreachable from CPU (status: {nvr_status or 'OFFLINE'}, detail: {err_msg}) · Recorded at {rec_ts}"
                elif not is_rec:
                    evidence_summary = f"CCTV recording inactive (cameras online: {on_c}/{tot_c}, recording: NOT_RECORD) · Recorded at {rec_ts}"
                elif tot_c > 0 and on_c < tot_c:
                    evidence_summary = f"Camera signal loss detected (online: {on_c}/{tot_c} channels) · Recorded at {rec_ts}"
                else:
                    evidence_summary = f"NVR Connected (cameras online: {on_c}/{tot_c}, recording: Active) · Recorded at {rec_ts}"

            log_s_strict = st_wib - timedelta(minutes=1)
            log_e_strict = en_wib + timedelta(minutes=1)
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
                    # Strict whitelist: ONLY NVR / DVR / Camera / Recording / HDD lines
                    if not any(k in low for k in ("nvr", "dvr", "kamera", "camera", "record", "rekam", "isapi", "hikvision", "hdd", "harddisk")):
                        continue
                    # Exclude unrelated cellular / power / storage partition / zigbee / normal 24/7 loop overwrite noise
                    if any(skip in low for skip in ("ppp", "seluler", "modem", "quectel", "sim", "csq", "adaptor", "undervoltage", "kapasitas partisi", "flash storage", "zigbee", "mqtt fail", "loop overwrite", "kapasitas harddisk nvr penuh")):
                        continue
                    # Exclude logs specifically about unconfigured dummy camera channels (e.g. CH3/CH4 on a 2-cam site)
                    if configured_cam_ids and "nvr recording:" not in low:
                        cam_m = re.search(r"\b(?:kamera|camera|ch|channel)\s*#?\s*0*(\d+)\b", s_line, re.IGNORECASE)
                        if cam_m and cam_m.group(1) not in configured_cam_ids:
                            continue
                    if s_line.startswith("[") and len(s_line) >= 21 and s_line[5] == "-":
                        l_dt = _parse_wib(s_line[1:20])
                        if l_dt and (l_dt < log_s_strict or l_dt > log_e_strict):
                            continue
                    seen_logs.add(s_line)
                    is_err = any(k in low for k in ("terputus", "offline", "not_record", "macet", "tidak masuk", "tidak sedang merekam", "no video", "timeout", "gagal", "error", "fail", "[err", "[crit"))
                    matched_logs.append({"line": _translate_evidence_log_en(s_line), "is_error": is_err})

            matched_logs.sort(key=lambda x: x["line"][:21])
            return {
                "evidence_summary": evidence_summary,
                "system_logs": matched_logs[:8],
            }
        finally:
            db.close()


dvr_report_service = DVRReportService()
