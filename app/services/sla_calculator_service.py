import re
import uuid
import logging
import calendar
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timedelta, timezone
from app.core.database import SessionLocal
from app.models.base_models import GatewayTelemetryHistory, GatewayIncidentAlert

logger = logging.getLogger("sla-calculator-service")

GAP_THRESHOLD_SECONDS = 900  # 15 Menit (900 detik): ambang batas offline valid, sinkron dengan Layer-2 HostProbe
WIB = timezone(timedelta(hours=7))


def _to_wib_str(dt: Optional[datetime], fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Mengonversi UTC/naive datetime dari database ke jam lokal WIB (UTC+7) tanpa embel-embel WIB."""
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(WIB).strftime(fmt)


def get_default_period_str(reference_dt: Optional[datetime] = None) -> str:
    """
    Menghasilkan string rentang tanggal bulan aktif berjalan dari tanggal 01 sampai hari ini (WIB) secara dinamis.
    Misal hari ini 05 Nov 2026 -> '01 Nov 2026 - 05 Nov 2026'.
    """
    if not reference_dt:
        reference_dt = datetime.now(timezone.utc).astimezone(WIB)
    year = reference_dt.year
    mon_name = reference_dt.strftime("%b")
    today_day = reference_dt.day
    return f"01 {mon_name} {year} - {today_day:02d} {mon_name} {year}"


class SLACalculatorService:
    """
    Automated SLA & Incident Calculator:
    Computes 100% real Uptime, Downtime, SLA % and Incident Trouble Events
    from PostgreSQL table 'gateway_telemetry_history' combined with kernel uptime.
    """

    @staticmethod
    def _parse_date_range(date_range_str: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Parses '01 Oct 2026 - 31 Oct 2026' or '2026-10-01 - 2026-10-31' into start and end datetimes."""
        if not date_range_str:
            return None, None
        try:
            parts = [p.strip() for p in date_range_str.split(" - ")]
            if len(parts) != 2:
                return None, None
            start_str, end_str = parts[0], parts[1]
            start_dt = None
            end_dt = None
            for fmt in ["%d %b %Y", "%Y-%m-%d", "%d/%m/%Y", "%d %B %Y"]:
                try:
                    start_dt = datetime.strptime(start_str, fmt)
                    end_dt = datetime.strptime(end_str, fmt).replace(hour=23, minute=59, second=59)
                    break
                except ValueError:
                    continue
            return start_dt, end_dt
        except Exception:
            return None, None

    @staticmethod
    def _format_duration(seconds: float) -> str:
        s = int(max(0, seconds))
        h = s // 3600
        m = (s % 3600) // 60
        if h > 0:
            return f"{h}h {m:02d}m"
        return f"{m}m"

    @staticmethod
    def _to_english_incident_desc(desc: Optional[str], metric: Optional[str] = None) -> str:
        """Converts Indonesian alert/incident descriptions into clean professional English."""
        if not desc:
            if metric == "cpu_modem":
                return "Modem USB Port Communication Lost ([MODEM-CPU: TERPUTUS])"
            elif metric == "cellular":
                return "Cellular Network Connection Disconnected (No Internet Data / CSQ 99)"
            elif metric in ["dvr", "cpu_dvr"]:
                return "Gateway CPU to NVR Communication Lost (NVR: OFFLINE)"
            elif metric == "recording":
                return "CCTV Cameras Not Recording"
            return "Normal Operation (No incidents detected)"

        t = str(desc)
        t = re.sub(r'Komunikasi\s+Port\s+USB\s+Modem\s+dengan\s+CPU\s+Terputus', 'Modem USB Port Communication Lost', t, flags=re.IGNORECASE)
        t = re.sub(r'Koneksi\s+Jaringan\s+Seluler\s+Terputus', 'Cellular Network Connection Disconnected', t, flags=re.IGNORECASE)
        t = re.sub(r'Aliran\s+Data\s+Internet\s+Mati', 'No Internet Data', t, flags=re.IGNORECASE)
        t = re.sub(r'Komunikasi\s+Gateway\s+CPU\s+ke\s+NVR\s+Surveillance\s+Terputus', 'Gateway CPU to NVR Communication Lost', t, flags=re.IGNORECASE)
        t = re.sub(r'Kamera\s+Hilang\s+Sinyal\s*/\s*No\s+Video', 'Camera Signal Loss / No Video', t, flags=re.IGNORECASE)
        t = re.sub(r'Kamera\s+Terputus\s*/\s*Offline', 'Camera Disconnected / Offline', t, flags=re.IGNORECASE)
        t = re.sub(r'Gangguan\s+Jaringan', 'Network Disruption', t, flags=re.IGNORECASE)
        t = re.sub(r'Gangguan', 'Incident', t, flags=re.IGNORECASE)
        t = re.sub(r'selama\s+(\d+)\s*Menit', r'for \1m', t, flags=re.IGNORECASE)
        t = re.sub(r'selama\s+(\d+)\s*Jam\s*(\d+)\s*Menit', r'for \1h \2m', t, flags=re.IGNORECASE)
        t = re.sub(r'selama\s+(\d+)\s*Jam', r'for \1h', t, flags=re.IGNORECASE)
        t = re.sub(r'(\d+)\s*Menit', r'\1m', t, flags=re.IGNORECASE)
        t = re.sub(r'(\d+)\s*Jam', r'\1h', t, flags=re.IGNORECASE)
        t = re.sub(r'Normal\s+Operation\s*\(No incidents detected\)', 'Normal Operation (No incidents detected)', t, flags=re.IGNORECASE)
        t = re.sub(r'Operasi\s+Normal', 'Normal Operation', t, flags=re.IGNORECASE)
        return t

    @staticmethod
    def parse_system_log_line(line_str: str, selected_cameras: Optional[set] = None) -> Tuple[Optional[str], Optional[bool], Optional[bool], Optional[bool], Optional[bool], float, Dict[int, str]]:
        """
        Parses a single log line from recent_system_logs:
        Returns:
            (ts_str, cpu_down, net_down, dvr_down, is_rec, rec_loss_ratio, cam_statuses)
        """
        m = re.search(r'\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]', line_str)
        if not m:
            return None, None, None, None, None, 0.0, {}
        ts_str = m.group(1)

        # 1. CPU - Modem & Gateway Heartbeat
        cpu_down = None
        if "[MODEM-CPU: TERPUTUS]" in line_str:
            cpu_down = True
        elif "[MODEM-CPU: OK]" in line_str or "[MQTT OK]" in line_str:
            cpu_down = False
        elif "[MQTT FAIL]" in line_str or "[MQTT ERROR]" in line_str:
            cpu_down = True

        # 2. Network Connection
        net_down = None
        if cpu_down is True:
            net_down = True  # Network interface runs on modem USB; modem loss cascades to cellular outage
        elif "[SIM: N/A (Modem Terputus)]" in line_str or re.search(r'\[SIM:\s*N/A\s*\(Modem Terputus\)', line_str, re.IGNORECASE):
            net_down = True  # Network down because modem disconnected
        elif re.search(r'\[SIM:\s*[^\\\]]*\(4G\s*LTE,\s*CSQ\s*([1-9]|[1-2][0-9]|3[0-1])\)', line_str, re.IGNORECASE):
            net_down = False  # Opsi A
        elif "[SIM:" in line_str:
            net_down = True   # Opsi B, C, D, F

        # 3. CPU – DVR Communication & CCTV Recording
        # Parameter CPU-DVR: [NVR-CPU: OK] -> Uptime (dvr_down=False). Selain itu -> Downtime (dvr_down=True).
        dvr_down = None
        is_rec = None
        rec_loss_ratio = 0.0
        cam_statuses: Dict[int, str] = {}

        if "[NVR-CPU: OK]" in line_str:
            dvr_down = False
        elif "[NVR-CPU:" in line_str:
            dvr_down = True
        elif "NVR:" in line_str:
            nvr_m = re.search(r'NVR:\s*([^\|]+)', line_str)
            if nvr_m:
                nvr_val = nvr_m.group(1).strip().upper()
                dvr_down = ("OFFLINE" in nvr_val)

        # Parameter NVR RECORDING:
        # Format: NVR RECORDING: (CAMERA 1 : NOT_RECORD, CAMERA 2 : NOT_RECORD, CAMERA 3 : NOT_RECORD, CAMERA 4 : NOT_RECORD)
        rec_m = re.search(r'NVR\s+RECORDING:\s*\((.*?)\)', line_str, re.IGNORECASE)
        if rec_m:
            cams_str = rec_m.group(1)
            cam_matches = re.findall(r'CAMERA\s+(\d+)\s*:\s*([A-Za-z0-9_]+)', cams_str, re.IGNORECASE)
            if selected_cameras:
                filtered_matches = [(cid, cst) for cid, cst in cam_matches if str(int(cid)) in selected_cameras]
                if filtered_matches:
                    cam_matches = filtered_matches
            if cam_matches:
                total_cams = len(cam_matches)
                rec_cams = 0
                for cid, cst in cam_matches:
                    cid_int = int(cid)
                    st_upper = cst.upper()
                    cam_statuses[cid_int] = st_upper
                    if "RECORD" in st_upper and "NOT" not in st_upper:
                        rec_cams += 1
                rec_loss_ratio = round((total_cams - rec_cams) / total_cams, 4) if total_cams > 0 else 0.0
                is_rec = (rec_cams > 0)
        elif "NVR RECORDING:" in line_str:
            if any(w in line_str for w in ["TERPUTUS", "LEPAS", "N/A", "OFFLINE"]):
                is_rec = False
                rec_loss_ratio = 1.0
            else:
                is_rec = True
                rec_loss_ratio = 0.0
        elif "NVR:" in line_str:
            nvr_m = re.search(r'NVR:\s*([^\|]+)', line_str)
            if nvr_m:
                nvr_val = nvr_m.group(1).strip().upper()
                if "OFFLINE" in nvr_val:
                    is_rec = False
                    rec_loss_ratio = 1.0
                else:
                    is_rec = ("SEDANG MEREKAM" in nvr_val or "MEREKAM" in nvr_val)
                    rec_loss_ratio = 0.0 if is_rec else 1.0

        # Cascading Downtime: If CPU cannot communicate with NVR/DVR (dvr_down is True),
        # CCTV video recording is also considered unreachable/halted from Gateway CPU's perspective.
        if dvr_down is True:
            is_rec = False
            rec_loss_ratio = 1.0

        return ts_str, cpu_down, net_down, dvr_down, is_rec, rec_loss_ratio, cam_statuses

    @staticmethod
    def _is_midnight_rollover_fp(
        payload: Optional[Dict[str, Any]],
        dt_wib: Optional[datetime] = None,
    ) -> bool:
        """
        Detects the SmartBox NVR ISAPI midnight rollover false positive:
        between 00:00 and 06:59 WIB (before UTC midnight), NVR ISAPI queries
        anchor `latest_record_time` at `YYYY-MM-DD 00:00:00 WIB`, causing healthy
        NVRs to report `is_recording=False` once past 01:00 WIB (age >= 60m).
        """
        if not payload or not isinstance(payload, dict):
            return False
        nvr = payload.get("nvr_surveillance")
        if not isinstance(nvr, dict):
            return False
        rec = nvr.get("recording")
        if not isinstance(rec, dict):
            return False
        latest_rt = str(rec.get("latest_record_time") or "")
        if " 00:00:00 " not in latest_rt:
            return False

        # Resolve local WIB hour from dt_wib or payload datetime_utc7
        hr_wib: Optional[int] = None
        if dt_wib is not None:
            hr_wib = dt_wib.hour
        else:
            ts_str = str(payload.get("datetime_utc7") or "")
            m_hr = re.search(r"\d{4}-\d{2}-\d{2}\s+(\d{2}):\d{2}", ts_str)
            if m_hr:
                try:
                    hr_wib = int(m_hr.group(1))
                except ValueError:
                    hr_wib = None
            else:
                hr_wib = datetime.now(timezone.utc).astimezone(WIB).hour

        if hr_wib is None or hr_wib >= 7:
            return False

        nvr_stat = str(nvr.get("status") or "").strip().upper()
        if nvr_stat in {"OFFLINE", "DISCONNECTED", "NOT_INSTALLED"}:
            return False
        return True

    @staticmethod
    def evaluate_record_status(
        payload: Optional[Dict[str, Any]],
        sim_status_db: Optional[str] = None,
        signal_csq_db: Optional[int] = None,
        nvr_status_db: Optional[str] = None,
        is_rec_db: Optional[bool] = None,
    ) -> Tuple[bool, bool, bool, bool]:
        """
        Evaluates real-time health from 'recent_system_logs' or structured payload:
        Returns:
            (cpu_modem_up: bool, network_up: bool, cpu_dvr_up: bool, is_recording: bool)

        Rules:
        1. CPU - Modem:
        - Uptime: [MODEM-CPU: OK]
        - Downtime: [MODEM-CPU: TERPUTUS]
        2. CPU – DVR Communication:
        - Uptime: [NVR-CPU: OK]
        - Downtime: [NVR-CPU: TERPUTUS] / any NVR-CPU not OK / NVR: OFFLINE
        3. CCTV Recording:
        - Parsed from NVR RECORDING: (CAMERA 1 : RECORD/NOT_RECORD, ...)
        4. Network Connection (SIM):
        - Uptime: Strictly Opsi A (<Operator> (4G LTE, CSQ <1-31>))
        - Downtime: Opsi B (ALIRAN DATA MATI), C (DICABUT), D (NO SIGNAL), F (CSQ 99)
        - EXCEPTION (Opsi E): [SIM: N/A (Modem Terputus)] is EXCLUDED from Network downtime
            (allocated to CPU-Modem downtime).
        """
        payload = payload if isinstance(payload, dict) else {}
        logs = payload.get("recent_system_logs")

        latest_log = None
        if isinstance(logs, list) and logs:
            for line in reversed(logs):
                if isinstance(line, str) and ("[MODEM-CPU:" in line or "[NVR-CPU:" in line or "NVR:" in line or "[SIM:" in line):
                    latest_log = line
                    break
        elif isinstance(logs, str) and logs.strip():
            for line in reversed(logs.strip().split("\n")):
                if "[MODEM-CPU:" in line or "[NVR-CPU:" in line or "NVR:" in line or "[SIM:" in line:
                    latest_log = line.strip()
                    break

        cpu_modem_up: Optional[bool] = None
        network_up: Optional[bool] = None
        cpu_dvr_up: Optional[bool] = None
        is_recording: Optional[bool] = None

        if latest_log:
            # 1. CPU - Modem & Gateway Heartbeat
            if "[MODEM-CPU: OK]" in latest_log or "[MQTT OK]" in latest_log:
                cpu_modem_up = True
            elif "[MODEM-CPU: TERPUTUS]" in latest_log or "[MQTT FAIL]" in latest_log or "[MQTT ERROR]" in latest_log:
                cpu_modem_up = False

            # 2. CPU – DVR Communication
            if "[NVR-CPU: OK]" in latest_log:
                cpu_dvr_up = True
            elif "[NVR-CPU:" in latest_log:
                cpu_dvr_up = False
            else:
                nvr_match = re.search(r'NVR:\s*([^\|]+)', latest_log)
                if nvr_match:
                    nvr_val = nvr_match.group(1).strip().upper()
                    cpu_dvr_up = ("OFFLINE" not in nvr_val)

            # CCTV Recording
            rec_m = re.search(r'NVR\s+RECORDING:\s*\((.*?)\)', latest_log, re.IGNORECASE)
            if rec_m:
                cams_str = rec_m.group(1)
                cam_matches = re.findall(r'CAMERA\s+(\d+)\s*:\s*([A-Za-z0-9_]+)', cams_str, re.IGNORECASE)
                if cam_matches:
                    rec_cams = sum(1 for cid, cst in cam_matches if "RECORD" in cst.upper() and "NOT" not in cst.upper())
                    is_recording = (rec_cams > 0)
            elif "NVR RECORDING:" in latest_log:
                is_recording = not any(w in latest_log for w in ["TERPUTUS", "LEPAS", "N/A", "OFFLINE"])
            elif "NVR:" in latest_log:
                nvr_match = re.search(r'NVR:\s*([^\|]+)', latest_log)
                if nvr_match:
                    nvr_val = nvr_match.group(1).strip().upper()
                    if "OFFLINE" in nvr_val:
                        is_recording = False
                    else:
                        is_recording = ("SEDANG MEREKAM" in nvr_val or "MEREKAM" in nvr_val)

            # Cascading Downtime: If CPU cannot communicate with NVR/DVR, recording is considered down
            if cpu_dvr_up is False:
                is_recording = False

            # 3. Network Connection (SIM)
            if cpu_modem_up is False:
                network_up = False
            elif "[SIM: N/A (Modem Terputus)]" in latest_log or re.search(r'\[SIM:\s*N/A\s*\(Modem Terputus\)', latest_log, re.IGNORECASE):
                network_up = False
            elif re.search(r'\[SIM:\s*[^\]]*\(4G\s*LTE,\s*CSQ\s*([1-9]|[1-2][0-9]|3[0-1])\)', latest_log, re.IGNORECASE):
                network_up = True  # Opsi A
            elif "[SIM:" in latest_log:
                network_up = False  # Opsi B, C, D, F

        # Fallbacks for records before recent_system_logs existed or if missing in log
        if cpu_modem_up is None:
            hw_conn = payload.get("hardware_connections", {}).get("modem_usb", {})
            if hw_conn.get("connected") is False or hw_conn.get("status") in ["FAIL", "DISCONNECTED"]:
                cpu_modem_up = False
            else:
                modem_obj = payload.get("modem_usb", {})
                cpu_modem_up = False if (modem_obj.get("connected") is False or modem_obj.get("connection_status") in ["DISCONNECTED", "FAIL"]) else True

        if cpu_dvr_up is None:
            nvr_obj = payload.get("nvr_surveillance", {})
            nvr_stat = str(nvr_obj.get("status") or nvr_status_db or "").upper()
            if nvr_stat == "OFFLINE" or nvr_obj.get("connected") is False:
                cpu_dvr_up = False
                is_recording = False
            else:
                cpu_dvr_up = True
                is_recording = is_rec_db if is_rec_db is not None else (nvr_obj.get("recording") is True or nvr_stat in ["RECORDING", "SEDANG MEREKAM"])

        if is_recording is None:
            is_recording = bool(is_rec_db)

        # Suppress SmartBox NVR ISAPI midnight rollover false positive (00:00-06:59 WIB)
        if cpu_dvr_up and is_recording is False and SLACalculatorService._is_midnight_rollover_fp(payload):
            is_recording = True

        if network_up is None:
            if not cpu_modem_up:
                network_up = False  # If modem hardware is down, network connection is down
            else:
                sim_obj = payload.get("cellular_sim", {})
                csq = signal_csq_db if signal_csq_db is not None else sim_obj.get("signal", {}).get("csq", 0)
                sim_ins = sim_obj.get("sim_inserted") if "sim_inserted" in sim_obj else (sim_status_db == "Aktif")
                conn_state = str(sim_obj.get("connection_state") or "").upper()
                net_mode = str(sim_obj.get("network_mode") or "").upper()
                csq_val = int(csq or 0)
                if sim_ins and (1 <= csq_val <= 31) and ("ONLINE" in conn_state or "AKTIF" in conn_state or "4G" in net_mode) and "MATI" not in conn_state:
                    network_up = True
                else:
                    network_up = False

        return cpu_modem_up, network_up, cpu_dvr_up, is_recording

    @staticmethod
    def resolve_device_type(payload: Optional[Dict[str, Any]], device_id: str = "") -> str:
        """
        Mengambil tipe/variant SmartBox langsung dari data MQTT (variant, flag, pqube_variant, dll).
        """
        if not payload or not isinstance(payload, dict):
            return "SmartBox Hitam"

        gw_sys = payload.get("gateway_system", {}) if isinstance(payload, dict) else {}
        hw = gw_sys.get("hardware", {}) if isinstance(gw_sys, dict) else {}
        site_info = payload.get("site_info", {}) if isinstance(payload, dict) else {}

        raw_var = (
            payload.get("variant")
            or payload.get("flag")
            or payload.get("pqube_variant")
            or payload.get("pqube_flag")
            or payload.get("pqube_type")
            or site_info.get("variant")
            or site_info.get("flag")
            or gw_sys.get("variant")
            or hw.get("variant")
            or hw.get("flag")
        )

        if raw_var and isinstance(raw_var, str):
            v_low = raw_var.strip().lower()
            if "hitam" in v_low:
                return "SmartBox Hitam"
            if "putih" in v_low:
                return "SmartBox Putih"
            return f"SmartBox {raw_var.strip().capitalize()}"

        model_str = (str(hw.get("model", "")) + " " + str(hw.get("type", ""))).lower()
        if "rpi" in model_str or "raspberry" in model_str or "hitam" in device_id.lower():
            return "SmartBox Hitam"
        if "dusun" in model_str or "dsgw" in model_str or "putih" in device_id.lower():
            return "SmartBox Putih"

        return "SmartBox Hitam"

    def _extract_minute_health_trends(
        self,
        rows: Optional[List[Any]] = None,
        live_payload: Optional[Dict[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
        """Extracts real per-minute CPU, RAM, and Disk telemetry trends from recent_system_logs and database history."""
        minute_health_map: Dict[str, Dict[str, Any]] = {}

        all_logs_sources = []
        if live_payload and live_payload.get("recent_system_logs"):
            all_logs_sources.append(live_payload.get("recent_system_logs"))
        if rows:
            for r in rows:
                logs = r.raw_payload.get("recent_system_logs") if (r and r.raw_payload) else None
                if logs:
                    all_logs_sources.append(logs)

        for logs in all_logs_sources:
            if isinstance(logs, str):
                logs = logs.strip().split("\n")
            for line in logs:
                line_str = str(line)
                ts_m = re.search(r'\[(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}):\d{2}\]', line_str)
                if not ts_m:
                    continue
                date_part = ts_m.group(1)  # YYYY-MM-DD
                time_part = ts_m.group(2)  # HH:MM
                min_k = f"{date_part} {time_part}"
                if min_k in minute_health_map:
                    continue

                cpu_m = re.search(r'CPU:\s*([0-9\.]+)\%', line_str)
                ram_m = re.search(r'RAM:\s*([0-9\.]+)\%', line_str)
                disk_m = re.search(r'Disk\s*/?\s*:\s*([0-9\.]+)\%', line_str)

                c_val = float(cpu_m.group(1)) if cpu_m else None
                r_val = float(ram_m.group(1)) if ram_m else None
                d_val = float(disk_m.group(1)) if disk_m else None

                if c_val is not None or r_val is not None or d_val is not None:
                    try:
                        dt_obj = datetime.strptime(date_part, "%Y-%m-%d")
                        day_num = dt_obj.day
                        date_key = dt_obj.strftime("%d %b")
                    except Exception:
                        day_num = 1
                        date_key = date_part

                    minute_health_map[min_k] = {
                        "date": f"{date_key} {time_part}",
                        "time": time_part,
                        "day": day_num,
                        "date_key": date_key,
                        "cpu": round(c_val, 1) if c_val is not None else 0,
                        "ram": round(r_val, 1) if r_val is not None else 0,
                        "disk": round(d_val, 1) if d_val is not None else 0,
                    }

        cpu_trend = []
        ram_trend = []
        sd_trend = []

        if minute_health_map:
            for k in sorted(minute_health_map.keys()):
                item = minute_health_map[k]
                cpu_trend.append({"date": item["date"], "time": item["time"], "day": item["day"], "date_key": item["date_key"], "value": item["cpu"]})
                ram_trend.append({"date": item["date"], "time": item["time"], "day": item["day"], "date_key": item["date_key"], "value": item["ram"]})
                sd_trend.append({"date": item["date"], "time": item["time"], "day": item["day"], "date_key": item["date_key"], "value": item["disk"]})
        elif rows:
            step = max(1, len(rows) // 30)
            sampled = rows[::step]
            if rows[-1] not in sampled:
                sampled.append(rows[-1])

            for r in sampled:
                r_wib = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                time_str = r_wib.strftime("%H:%M")
                day_num = r_wib.day
                date_key = r_wib.strftime("%d %b")
                dt_label = f"{date_key} {time_str}"

                c_val = int(round(r.cpu_percent or 0))
                ram_pct = int(round((r.ram_used_mb / r.ram_total_mb * 100))) if r.ram_total_mb else 25
                d_val = int(round(r.disk_used_percent or 50))

                cpu_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": c_val})
                ram_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": ram_pct})
                sd_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": d_val})
        elif live_payload:
            now_dt = datetime.now(WIB)
            time_str = now_dt.strftime("%H:%M")
            day_num = now_dt.day
            date_key = now_dt.strftime("%d %b")
            dt_label = f"{date_key} {time_str}"
            c_val = round(float(live_payload.get("gateway_system", {}).get("cpu", {}).get("usage_percent", 0)), 1)
            r_val = round(float(live_payload.get("gateway_system", {}).get("memory", {}).get("usage_percent", 0)), 1)
            d_val = round(float(live_payload.get("flash_storage", {}).get("disk_usage", {}).get("root_used_percent", 0)), 1)
            cpu_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": c_val})
            ram_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": r_val})
            sd_trend.append({"date": dt_label, "time": time_str, "day": day_num, "date_key": date_key, "value": d_val})

        # Collect all points for real historical resource stats (CPU, RAM, Storage)
        all_cpus: List[float] = []
        all_rams: List[float] = []
        all_disks: List[float] = []

        if minute_health_map:
            for item in minute_health_map.values():
                if item.get("cpu") is not None:
                    all_cpus.append(float(item["cpu"]))
                if item.get("ram") is not None:
                    all_rams.append(float(item["ram"]))
                if item.get("disk") is not None:
                    all_disks.append(float(item["disk"]))
        elif rows:
            for r in rows:
                if r.cpu_percent is not None:
                    all_cpus.append(float(r.cpu_percent))
                if r.ram_used_mb is not None and r.ram_total_mb:
                    all_rams.append(float(round(r.ram_used_mb / r.ram_total_mb * 100.0, 1)))
                if r.disk_used_percent is not None:
                    all_disks.append(float(r.disk_used_percent))

        live_cpu = float(live_payload.get("gateway_system", {}).get("cpu", {}).get("usage_percent", 25.0)) if live_payload else 25.0
        live_ram = float(live_payload.get("gateway_system", {}).get("memory", {}).get("usage_percent", 35.0)) if live_payload else 35.0
        live_disk = float(live_payload.get("flash_storage", {}).get("partitions", [{}])[0].get("used_percent", 50.0)) if live_payload else 50.0

        if not all_cpus and live_cpu is not None:
            all_cpus.append(live_cpu)
        if not all_rams and live_ram is not None:
            all_rams.append(live_ram)
        if not all_disks and live_disk is not None:
            all_disks.append(live_disk)

        avg_cpu = round(sum(all_cpus) / len(all_cpus), 1) if all_cpus else round(live_cpu, 1)
        max_cpu = round(max(all_cpus), 1) if all_cpus else avg_cpu
        gt_80_cpu_mins = len([v for v in all_cpus if v > 80.0])
        cpu_gt_80_str = f"{gt_80_cpu_mins // 60}h {gt_80_cpu_mins % 60}m" if gt_80_cpu_mins > 0 else "-"

        avg_ram = round(sum(all_rams) / len(all_rams), 1) if all_rams else round(live_ram, 1)
        max_ram = round(max(all_rams), 1) if all_rams else avg_ram
        gt_80_ram_mins = len([v for v in all_rams if v > 80.0])
        ram_gt_80_str = f"{gt_80_ram_mins // 60}h {gt_80_ram_mins % 60}m" if gt_80_ram_mins > 0 else "-"

        avg_sd = round(sum(all_disks) / len(all_disks), 1) if all_disks else round(live_disk, 1)
        max_sd = round(max(all_disks), 1) if all_disks else avg_sd
        gt_90_sd_mins = len([v for v in all_disks if v > 90.0])
        sd_gt_90_str = f"{gt_90_sd_mins // 60}h {gt_90_sd_mins % 60}m" if gt_90_sd_mins > 0 else "-"

        health_stats = {
            "cpu_avg": int(round(avg_cpu)),
            "cpu_max": int(round(max_cpu)),
            "cpu_gt_80_duration": cpu_gt_80_str,
            "ram_avg": int(round(avg_ram)),
            "ram_max": int(round(max_ram)),
            "ram_gt_80_duration": ram_gt_80_str,
            "sd_avg": int(round(avg_sd)),
            "sd_max": int(round(max_sd)),
            "sd_gt_90_duration": sd_gt_90_str,
        }

        return cpu_trend, ram_trend, sd_trend, health_stats

    @staticmethod
    def calculate_observation_window(
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        now_wib: Optional[datetime] = None
    ) -> Tuple[float, float]:
        """
        Calculates consistent observation window across batch summary and daily breakdown:
        Past days = 86400s each (from 00:00:00 to 23:59:59).
        Ongoing today = from 00:00:00 to min(now_wib, end_dt).
        Returns:
            (total_obs_seconds: float, total_obs_minutes: float)
        """
        from datetime import datetime, timezone, timedelta
        WIB = timezone(timedelta(hours=7))
        if not now_wib:
            now_wib = datetime.now(timezone.utc).astimezone(WIB)

        if not start_dt or not end_dt:
            start_dt = datetime(now_wib.year, now_wib.month, 1, 0, 0, 0, tzinfo=WIB)
            end_dt = now_wib

        s_dt = start_dt.astimezone(WIB) if start_dt.tzinfo else start_dt.replace(tzinfo=timezone.utc).astimezone(WIB)
        e_dt = end_dt.astimezone(WIB) if end_dt.tzinfo else end_dt.replace(tzinfo=timezone.utc).astimezone(WIB)

        s_date = s_dt.date()
        e_date = e_dt.date()

        total_obs_sec = 0.0
        cur_date = s_date
        while cur_date <= e_date:
            d_start = datetime(cur_date.year, cur_date.month, cur_date.day, 0, 0, 0, tzinfo=WIB)
            d_end = datetime(cur_date.year, cur_date.month, cur_date.day, 23, 59, 59, tzinfo=WIB)
            if cur_date == now_wib.date():
                d_end = min(d_end, now_wib)
            day_sec = min(86400.0, max(60.0, (d_end - d_start).total_seconds()))
            total_obs_sec += day_sec
            cur_date += timedelta(days=1)

        total_obs_sec = max(3600.0, total_obs_sec)
        return total_obs_sec, round(total_obs_sec / 60.0, 1)

    def get_fast_batch_sla_summary(
        self,
        device_ids: List[str],
        date_range_str: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Blazing fast batch SLA summary for paginated table listings.
        Uses a SINGLE SQL aggregate query across all device IDs instead of looping heavy log parsing.
        """
        import time as _time
        now_ts = _time.time()

        if not device_ids:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        uncached_ids: List[str] = []

        if not hasattr(self, "_sla_mem_cache"):
            self._sla_mem_cache = {}

        for dev_id in device_ids:
            cache_key = f"{dev_id}_{date_range_str or ''}"
            if cache_key in self._sla_mem_cache:
                entry_ts, cached_val = self._sla_mem_cache[cache_key]
                if (now_ts - entry_ts) < 45.0:
                    results[dev_id] = {
                        "gateway_uptime_str": cached_val.get("gateway_uptime_str", "0m"),
                        "gateway_offline_str": cached_val.get("gateway_offline_str", "0m"),
                        "gateway_sla_pct": cached_val.get("gateway_sla_pct", 100.0),
                        "cellular_uptime_str": cached_val.get("cellular_uptime_str", "0m"),
                        "cellular_offline_str": cached_val.get("cellular_offline_str", "0m"),
                        "cellular_sla_pct": cached_val.get("cellular_sla_pct", 100.0),
                        "cpu_dvr_uptime_str": cached_val.get("cpu_dvr_uptime_str", "0m"),
                        "cpu_dvr_offline_str": cached_val.get("cpu_dvr_offline_str", "0m"),
                        "cpu_dvr_success_rate": cached_val.get("cpu_dvr_success_rate", 100.0),
                        "dvr_uptime_str": cached_val.get("dvr_uptime_str", "0m"),
                        "dvr_offline_str": cached_val.get("dvr_offline_str", "0m"),
                        "dvr_sla_pct": cached_val.get("dvr_sla_pct", 100.0),
                        "events_count": len(cached_val.get("trouble_events", [])),
                        "cellular_events_count": len([e for e in cached_val.get("trouble_events", []) if e.get("metric") in ["cellular", "cpu_modem"]]),
                        "dvr_events_count": len([e for e in cached_val.get("trouble_events", []) if e.get("metric") in ["cpu_dvr", "recording"]]),
                    }
                    continue
            uncached_ids.append(dev_id)

        if not uncached_ids:
            return results

        start_dt, end_dt = self._parse_date_range(date_range_str)
        from datetime import datetime, timezone, timedelta
        WIB = timezone(timedelta(hours=7))
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        if not start_dt or not end_dt:
            start_dt = datetime(now_wib.year, now_wib.month, 1, 0, 0, 0, tzinfo=WIB)
            end_dt = now_wib

        total_obs_sec, total_obs_min = self.calculate_observation_window(start_dt, end_dt, now_wib)

        db = None
        device_metric_down: Dict[str, Dict[str, float]] = {d: {} for d in uncached_ids}
        device_metric_counts: Dict[str, Dict[str, int]] = {d: {} for d in uncached_ids}

        db_available = getattr(self, "_db_available", True)
        last_db_err = getattr(self, "_last_db_err_time", 0.0)

        if db_available or (now_ts - last_db_err) >= 30.0:
            try:
                db = SessionLocal()
                s_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
                e_utc = end_dt.astimezone(timezone.utc) if end_dt.tzinfo else (end_dt - timedelta(hours=7))
                
                from sqlalchemy import func
                alert_aggregates = (
                    db.query(
                        GatewayIncidentAlert.device_id,
                        GatewayIncidentAlert.metric,
                        func.count(GatewayIncidentAlert.id).label("cnt"),
                        func.sum(GatewayIncidentAlert.duration_minutes).label("tot_down"),
                    )
                    .filter(
                        GatewayIncidentAlert.device_id.in_(uncached_ids),
                        GatewayIncidentAlert.start_time >= s_utc,
                        GatewayIncidentAlert.start_time <= e_utc,
                    )
                    .group_by(GatewayIncidentAlert.device_id, GatewayIncidentAlert.metric)
                    .all()
                )

                for dev_id, metric, cnt, tot_down in alert_aggregates:
                    if dev_id in device_metric_down:
                        device_metric_down[dev_id][metric] = float(tot_down or 0.0)
                        device_metric_counts[dev_id][metric] = int(cnt or 0)
                self._db_available = True
            except Exception as e:
                self._db_available = False
                self._last_db_err_time = _time.time()
                logger.debug(f"Fast batch SLA query fallback: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass

        for dev_id in uncached_ids:
            m_down = device_metric_down.get(dev_id, {})
            m_cnt = device_metric_counts.get(dev_id, {})

            cpu_modem_down_min = m_down.get("cpu_modem", 0.0)
            cell_down_min = max(m_down.get("cellular", 0.0), cpu_modem_down_min)
            cpu_dvr_down_min = m_down.get("cpu_dvr", 0.0)
            rec_down_min = m_down.get("recording") if "recording" in m_down else cpu_dvr_down_min
            tot_events = sum(m_cnt.values())
            cell_events_cnt = m_cnt.get("cellular", 0) + m_cnt.get("cpu_modem", 0)
            dvr_events_cnt = m_cnt.get("cpu_dvr", 0) + m_cnt.get("recording", 0)

            up_cpu_modem_min = max(0.0, total_obs_min - cpu_modem_down_min)
            sr_cpu_modem = round(max(0.0, min(100.0, (up_cpu_modem_min / max(1.0, total_obs_min)) * 100.0)), 1)

            up_cell_min = max(0.0, total_obs_min - cell_down_min)
            sr_cell = round(max(0.0, min(100.0, (up_cell_min / max(1.0, total_obs_min)) * 100.0)), 1)

            up_cpu_dvr_min = max(0.0, total_obs_min - cpu_dvr_down_min)
            sr_cpu_dvr = round(max(0.0, min(100.0, (up_cpu_dvr_min / max(1.0, total_obs_min)) * 100.0)), 1)

            up_rec_min = max(0.0, total_obs_min - rec_down_min)
            sr_rec = round(max(0.0, min(100.0, (up_rec_min / max(1.0, total_obs_min)) * 100.0)), 1)

            fast_item = {
                "gateway_uptime_str": self._format_duration(up_cpu_modem_min * 60.0),
                "gateway_offline_str": self._format_duration(cpu_modem_down_min * 60.0),
                "gateway_sla_pct": sr_cpu_modem,
                "cellular_uptime_str": self._format_duration(up_cell_min * 60.0),
                "cellular_offline_str": self._format_duration(cell_down_min * 60.0),
                "cellular_sla_pct": sr_cell,
                "cpu_dvr_uptime_str": self._format_duration(up_cpu_dvr_min * 60.0),
                "cpu_dvr_offline_str": self._format_duration(cpu_dvr_down_min * 60.0),
                "cpu_dvr_success_rate": sr_cpu_dvr,
                "dvr_uptime_str": self._format_duration(up_rec_min * 60.0),
                "dvr_offline_str": self._format_duration(rec_down_min * 60.0),
                "dvr_sla_pct": sr_rec,
                "events_count": tot_events,
                "cellular_events_count": cell_events_cnt,
                "dvr_events_count": dvr_events_cnt,
            }
            results[dev_id] = fast_item

        return results

    @staticmethod
    def _is_uuid(val: Any) -> bool:
        if isinstance(val, uuid.UUID):
            return True
        if not val or not isinstance(val, str):
            return False
        try:
            uuid.UUID(str(val))
            return True
        except (ValueError, AttributeError):
            return False

    def get_fast_batch_telemetry_aggregates(
        self,
        device_ids: List[str],
        date_range_str: Optional[str] = None
    ) -> Dict[str, Dict[str, Any]]:
        """
        Fast batch aggregate query for RSRP, Temp, CPU, RAM, Disk across device IDs.
        Runs 1 single GROUP BY SQL query in PostgreSQL in <50ms.
        """
        if not device_ids:
            return {}

        start_dt, end_dt = self._parse_date_range(date_range_str)
        from datetime import datetime, timezone, timedelta
        WIB = timezone(timedelta(hours=7))
        now_wib = datetime.now(timezone.utc).astimezone(WIB)

        if not start_dt or not end_dt:
            start_dt = datetime(now_wib.year, now_wib.month, 1, 0, 0, 0, tzinfo=WIB)
            end_dt = now_wib

        s_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
        e_utc = end_dt.astimezone(timezone.utc) if end_dt.tzinfo else (end_dt - timedelta(hours=7))

        res_map: Dict[str, Dict[str, Any]] = {}
        db = None
        try:
            db = SessionLocal()
            from sqlalchemy import func
            from app.models.gateway_models import Device

            uuid_list = [uuid.UUID(str(d)) for d in device_ids if self._is_uuid(d)]
            dev_rows = db.query(Device.id, Device.name).filter(
                (Device.name.in_(device_ids)) | (Device.id.in_(uuid_list))
            ).all()
            uuid_to_name = {r.id: r.name for r in dev_rows}
            target_uuids = list(uuid_to_name.keys())
            if not target_uuids:
                return {}

            records = (
                db.query(
                    GatewayTelemetryHistory.device_id,
                    func.avg(GatewayTelemetryHistory.temperature_c).label("avg_temp"),
                    func.min(GatewayTelemetryHistory.temperature_c).label("min_temp"),
                    func.max(GatewayTelemetryHistory.temperature_c).label("max_temp"),
                    func.avg(GatewayTelemetryHistory.signal_csq).label("avg_csq"),
                    func.avg(GatewayTelemetryHistory.signal_rsrp).label("avg_rsrp"),
                    func.avg(GatewayTelemetryHistory.cpu_percent).label("avg_cpu"),
                    func.max(GatewayTelemetryHistory.cpu_percent).label("max_cpu"),
                    func.avg(GatewayTelemetryHistory.ram_used_mb / func.nullif(GatewayTelemetryHistory.ram_total_mb, 0) * 100.0).label("avg_ram"),
                    func.max(GatewayTelemetryHistory.ram_used_mb / func.nullif(GatewayTelemetryHistory.ram_total_mb, 0) * 100.0).label("max_ram"),
                    func.avg(GatewayTelemetryHistory.disk_used_percent).label("avg_disk"),
                    func.max(GatewayTelemetryHistory.disk_used_percent).label("max_disk"),
                )
                .filter(
                    GatewayTelemetryHistory.device_id.in_(target_uuids),
                    GatewayTelemetryHistory.deleted_at.is_(None),
                    GatewayTelemetryHistory.recorded_at >= s_utc,
                    GatewayTelemetryHistory.recorded_at <= e_utc,
                )
                .group_by(GatewayTelemetryHistory.device_id)
                .all()
            )
            for r in records:
                dev = uuid_to_name.get(r.device_id, str(r.device_id))
                csq_f = float(r.avg_csq) if r.avg_csq is not None else 0.0
                if r.avg_rsrp is not None:
                    rsrp_val = int(round(float(r.avg_rsrp)))
                elif csq_f > 0:
                    rsrp_val = int(round(-(113 - 2 * csq_f)))
                else:
                    rsrp_val = -85

                avg_t = int(round(float(r.avg_temp))) if r.avg_temp is not None else 42
                min_t = round(float(r.min_temp), 1) if r.min_temp is not None else None
                max_t = round(float(r.max_temp), 1) if r.max_temp is not None else None

                res_map[dev] = {
                    "avg_temp": avg_t,
                    "min_temp": min_t,
                    "max_temp": max_t,
                    "avg_rsrp": rsrp_val,
                    "avg_cpu": int(round(float(r.avg_cpu))) if r.avg_cpu is not None else 25,
                    "max_cpu": int(round(float(r.max_cpu))) if r.max_cpu is not None else 50,
                    "avg_ram": int(round(float(r.avg_ram))) if r.avg_ram is not None else 35,
                    "max_ram": int(round(float(r.max_ram))) if r.max_ram is not None else 50,
                    "avg_disk": int(round(float(r.avg_disk))) if r.avg_disk is not None else 50,
                    "max_disk": int(round(float(r.max_disk))) if r.max_disk is not None else 75,
                }
        except Exception as e:
            logger.debug(f"get_fast_batch_telemetry_aggregates fallback: {e}")
        finally:
            if db:
                try:
                    db.close()
                except Exception:
                    pass

        return res_map

    def preload_alerts_for_devices(
        self,
        device_ids: List[str],
        date_range_str: Optional[str] = None
    ) -> Dict[str, List[GatewayIncidentAlert]]:
        """Batch preloads incident alerts for a list of device IDs in 1 single database query."""
        if not device_ids:
            return {}
        start_dt, end_dt = self._parse_date_range(date_range_str)
        alerts_by_dev: Dict[str, List[GatewayIncidentAlert]] = {d: [] for d in device_ids}

        db_available = getattr(self, "_db_available", True)
        last_db_err = getattr(self, "_last_db_err_time", 0.0)
        import time as _time
        now_ts = _time.time()

        if db_available or (now_ts - last_db_err) >= 30.0:
            db = None
            try:
                db = SessionLocal()
                from app.models.gateway_models import Device
                uuid_list = [uuid.UUID(str(d)) for d in device_ids if self._is_uuid(d)]
                dev_rows = db.query(Device.id, Device.name).filter(
                    (Device.name.in_(device_ids)) | (Device.id.in_(uuid_list))
                ).all()
                uuid_to_name = {r.id: r.name for r in dev_rows}
                name_to_uuid = {r.name: r.id for r in dev_rows}
                target_uuids = list(uuid_to_name.keys())

                query = db.query(GatewayIncidentAlert).filter(GatewayIncidentAlert.device_id.in_(target_uuids))
                if start_dt and end_dt:
                    from datetime import timedelta, timezone
                    s_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
                    e_utc = end_dt.astimezone(timezone.utc) if end_dt.tzinfo else (end_dt - timedelta(hours=7))
                    query = query.filter(
                        (GatewayIncidentAlert.start_time >= s_utc) & (GatewayIncidentAlert.start_time <= e_utc)
                    )
                all_alerts = query.order_by(GatewayIncidentAlert.start_time.desc()).all()
                for a in all_alerts:
                    dev_key = uuid_to_name.get(a.device_id, str(a.device_id))
                    if dev_key in alerts_by_dev:
                        alerts_by_dev[dev_key].append(a)
                self._db_available = True
            except Exception as e:
                self._db_available = False
                self._last_db_err_time = _time.time()
                logger.debug(f"Error preloading alerts: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass
        return alerts_by_dev

    def preload_history_for_devices(
        self,
        device_ids: List[str],
        date_range_str: Optional[str] = None
    ) -> Dict[str, List[GatewayTelemetryHistory]]:
        """Batch preloads telemetry history rows for a list of device IDs in 1 single database query."""
        if not device_ids:
            return {}
        start_dt, end_dt = self._parse_date_range(date_range_str)
        rows_by_dev: Dict[str, List[GatewayTelemetryHistory]] = {d: [] for d in device_ids}

        db_available = getattr(self, "_db_available", True)
        last_db_err = getattr(self, "_last_db_err_time", 0.0)
        import time as _time
        now_ts = _time.time()

        if db_available or (now_ts - last_db_err) >= 30.0:
            db = None
            try:
                db = SessionLocal()
                from app.models.gateway_models import Device
                uuid_list = [uuid.UUID(str(d)) for d in device_ids if self._is_uuid(d)]
                dev_rows = db.query(Device.id, Device.name).filter(
                    (Device.name.in_(device_ids)) | (Device.id.in_(uuid_list))
                ).all()
                uuid_to_name = {r.id: r.name for r in dev_rows}
                target_uuids = list(uuid_to_name.keys())

                query = db.query(GatewayTelemetryHistory).filter(
                    GatewayTelemetryHistory.device_id.in_(target_uuids),
                    GatewayTelemetryHistory.deleted_at.is_(None)
                )
                if start_dt and end_dt:
                    from datetime import timedelta, timezone
                    s_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
                    e_utc = end_dt.astimezone(timezone.utc) if end_dt.tzinfo else (end_dt - timedelta(hours=7))
                    query = query.filter(
                        (GatewayTelemetryHistory.recorded_at >= s_utc) & (GatewayTelemetryHistory.recorded_at <= e_utc)
                    )
                all_rows = query.order_by(GatewayTelemetryHistory.device_id, GatewayTelemetryHistory.recorded_at.asc()).all()
                for r in all_rows:
                    dev_key = uuid_to_name.get(r.device_id, str(r.device_id))
                    if dev_key in rows_by_dev:
                        rows_by_dev[dev_key].append(r)
                self._db_available = True
            except Exception as e:
                self._db_available = False
                self._last_db_err_time = _time.time()
                logger.debug(f"Error preloading history: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass
        return rows_by_dev

    @staticmethod
    def _parse_nvr_alert_ts_wib(text: Optional[str]) -> Optional[datetime]:
        """Parses NVR alert / latest_record_time timestamps (WITA->WIB or WIB) into WIB-aware datetime."""
        s = str(text or "").strip()
        if not s:
            return None
        # Format: '2026-12-08 12:32:00 WITA (11:32:00 WIB)'
        m_wita = re.search(
            r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+WITA\s*\((\d{2}:\d{2}:\d{2})\s+WIB\)',
            s,
            re.IGNORECASE,
        )
        if m_wita:
            try:
                wita_dt = datetime.strptime(
                    f"{m_wita.group(1)} {m_wita.group(2)}", "%Y-%m-%d %H:%M:%S"
                ).replace(tzinfo=timezone(timedelta(hours=8)))
                return wita_dt.astimezone(WIB)
            except Exception:
                pass
        # Format: '2026-12-08 12:32:00 WITA'
        m_wita_only = re.search(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+WITA\b', s, re.IGNORECASE)
        if m_wita_only:
            try:
                wita_dt = datetime.strptime(m_wita_only.group(1), "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone(timedelta(hours=8))
                )
                return wita_dt.astimezone(WIB)
            except Exception:
                pass
        # Format: '2026-12-08 11:32:00' (WIB)
        m_std = re.search(r'(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})', s)
        if m_std:
            try:
                return datetime.strptime(m_std.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
            except Exception:
                pass
        return None

    @staticmethod
    def _resolve_configured_cam_ids(live_payload: Optional[Dict[str, Any]]) -> set:
        """Returns configured camera IDs as strings, filtering out unconfigured dummy NVR slots."""
        if not live_payload or not isinstance(live_payload, dict):
            return set()
        dev_p = live_payload.get("property") or {}
        if isinstance(dev_p, dict):
            prop_c = dev_p.get("selected_cameras")
            if prop_c and isinstance(prop_c, list) and len(prop_c) > 0:
                return {str(x) for x in prop_c}
            tot_c_cfg = dev_p.get("total_cameras")
            if isinstance(tot_c_cfg, (int, float)) and int(tot_c_cfg) > 0:
                return {str(i + 1) for i in range(int(tot_c_cfg))}
        raw_c_list = (live_payload.get("nvr_surveillance") or {}).get("cameras", {}).get("camera_list", [])
        if raw_c_list:
            real_c = [
                c for c in raw_c_list
                if not (
                    c.get("enabled") is False
                    and (c.get("resolution") == "NO VIDEO" or c.get("resolution_raw") == "NO VIDEO")
                )
            ]
            if real_c and len(real_c) < len(raw_c_list):
                return {str(c.get("id")) for c in real_c if c.get("id") is not None}
            return {str(c.get("id")) for c in raw_c_list if c.get("id") is not None}
        return set()

    def _extract_active_recording_stalls(
        self,
        live_payload: Optional[Dict[str, Any]],
        now_wib: datetime,
        fallback_start_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        Single Source of Truth for ongoing CCTV recording stalls / camera offline events
        resolved from real NVR telemetry (`active_alerts` and `nvr_surveillance.recording.latest_record_time`)
        instead of the rolling 3-minute `recent_system_logs` buffer.
        """
        if not live_payload or not isinstance(live_payload, dict):
            return []

        m_ok, net_ok, dvr_ok, is_rec_active = self.evaluate_record_status(live_payload)
        if not dvr_ok:
            return []

        is_midnight_fp = self._is_midnight_rollover_fp(live_payload, now_wib)

        conf_cam_ids = self._resolve_configured_cam_ids(live_payload)
        nvr = live_payload.get("nvr_surveillance") or {}
        rec = nvr.get("recording") or {}

        # Resolve NVR-level fallback stall start timestamp from latest_record_time / minutes_since_last_record
        nvr_stall_dt: Optional[datetime] = None
        if rec.get("is_stalled") or float(rec.get("minutes_since_last_record") or 0) > 0:
            nvr_stall_dt = self._parse_nvr_alert_ts_wib(rec.get("latest_record_time"))
            if not nvr_stall_dt and float(rec.get("minutes_since_last_record") or 0) > 0:
                nvr_stall_dt = now_wib - timedelta(minutes=float(rec.get("minutes_since_last_record")))

        alerts_obj = live_payload.get("active_alerts") or {}
        alerts_all = alerts_obj.get("all") or alerts_obj.get("nvr") or []
        stalls: List[Dict[str, Any]] = []
        seen_titles = set()

        for a in alerts_all:
            if not isinstance(a, dict):
                continue
            code = str(a.get("code") or "").upper()
            msg = str(a.get("message") or "")
            comp = str(a.get("component") or "")

            # Exclude HDD full (24/7 loop overwrite) & generic umbrella code when per-camera alerts exist
            if "HDD_FULL" in code or "STORAGE" in code:
                continue
            if "CAMERA_RECORDING_STALLED" not in code and "CAMERA_OFFLINE" not in code:
                continue
            if is_midnight_fp and "CAMERA_RECORDING_STALLED" in code:
                continue

            cam_m = re.search(r'\b(?:kamera|camera|ch|channel)\s*#?\s*0*(\d+)\b', f"{comp} {msg}", re.IGNORECASE)
            cam_id_str = cam_m.group(1) if cam_m else None
            if conf_cam_ids and cam_id_str and cam_id_str not in conf_cam_ids:
                continue

            a_dt = (
                self._parse_nvr_alert_ts_wib(msg)
                or nvr_stall_dt
                or fallback_start_dt
                or (now_wib - timedelta(minutes=1))
            )
            if a_dt > now_wib:
                a_dt = now_wib

            dur_sec = max(60.0, (now_wib - a_dt).total_seconds())
            dur_m = max(1, int(round(dur_sec / 60.0)))
            dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")

            comp_en = re.sub(r"\bKamera\b", "Camera", comp, flags=re.IGNORECASE).strip() or (f"Camera #{cam_id_str}" if cam_id_str else "Camera")
            if "CAMERA_RECORDING_STALLED" in code:
                a_title = f"{comp_en} Video Recording Stalled"
                a_desc = f"{comp_en} video stream is not writing to NVR storage."
            else:
                a_title = f"{comp_en} Signal Loss / No Video"
                a_desc = f"{comp_en} reported no video signal on NVR channel."

            if a_title in seen_titles:
                continue
            seen_titles.add(a_title)
            stalls.append({
                "cam_id": cam_id_str,
                "start_dt": a_dt,
                "duration_minutes": float(dur_m),
                "duration": dur_str,
                "title": a_title,
                "description": a_desc,
                "code": code,
            })

        # Fallback: if NVR is connected & not recording (or stalled) with no per-camera active alerts
        if not stalls and (not is_rec_active or rec.get("is_stalled")):
            rec_stop_s = nvr_stall_dt or fallback_start_dt or (now_wib - timedelta(minutes=30))
            if rec_stop_s > now_wib:
                rec_stop_s = now_wib
            dur_sec = max(60.0, (now_wib - rec_stop_s).total_seconds())
            dur_m = max(1, int(round(dur_sec / 60.0)))
            dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
            tot_configured = len(conf_cam_ids) if conf_cam_ids else 2
            stalls.append({
                "cam_id": None,
                "start_dt": rec_stop_s,
                "duration_minutes": float(dur_m),
                "duration": dur_str,
                "title": f"CCTV Video Recording Stopped (0/{tot_configured} Channels Writing to HDD)",
                "description": "Communication between CPU and NVR is established, but CCTV video recording is inactive. No camera video stream is currently being written to storage.",
                "code": "NVR_RECORDING_STOPPED",
            })

        return stalls

    @staticmethod
    def _is_generic_offline_alert(text: Optional[str]) -> bool:
        """True if an alert/event represents generic Gateway/Device Offline or Power Brownout rather than a specific Cellular/Modem fault."""
        low = str(text or "").lower()
        if any(k in low for k in ("modem-cpu", "usb", "serial", "sim", "no internet", "csq", "carrier", "cellular network")):
            return False
        return any(k in low for k in ("gateway offline", "device offline", "telemetry disconnected", "telemetry stopped", "voltage drop", "brownout"))

    def calculate_device_sla(
        self,
        device_id: str,
        live_payload: Optional[Dict[str, Any]] = None,
        date_range_str: Optional[str] = None,
        date_range: Optional[str] = None,
        skip_history_rows: bool = False,
        preloaded_alerts: Optional[List[GatewayIncidentAlert]] = None,
        preloaded_rows: Optional[List[GatewayTelemetryHistory]] = None,
        exclude_device_offline: bool = False,
    ) -> Dict[str, Any]:
        if not date_range_str and date_range:
            date_range_str = date_range

        # 1. Fast in-memory cache check (45s TTL)
        import time as _time
        now_ts = _time.time()
        cache_key = f"{device_id}_{date_range_str or ''}{'_cellonly' if exclude_device_offline else ''}"
        if hasattr(self, "_sla_mem_cache") and cache_key in self._sla_mem_cache:
            entry_ts, cached_val = self._sla_mem_cache[cache_key]
            if (now_ts - entry_ts) < 45.0:
                return cached_val

        # 2. Database connection circuit breaker to prevent blocking socket timeouts
        db_available = getattr(self, "_db_available", True)
        last_db_err = getattr(self, "_last_db_err_time", 0.0)
        db = None

        rows: List[GatewayTelemetryHistory] = preloaded_rows if preloaded_rows is not None else []
        alerts: List[GatewayIncidentAlert] = preloaded_alerts if preloaded_alerts is not None else []
        start_dt, end_dt = self._parse_date_range(date_range_str)

        # Only query database if history is needed and was not preloaded, or alerts were not preloaded
        need_query_rows = (preloaded_rows is None) and (not skip_history_rows)
        need_query_alerts = preloaded_alerts is None

        if need_query_rows or need_query_alerts:
            if db_available or (now_ts - last_db_err) >= 30.0:
                try:
                    db = SessionLocal()
                except Exception:
                    self._db_available = False
                    self._last_db_err_time = now_ts
                    db = None

            if db:
                try:
                    from app.models.gateway_models import Device
                    dev_obj = None
                    if self._is_uuid(device_id):
                        dev_obj = db.query(Device).filter(Device.id == uuid.UUID(str(device_id))).first()
                    if not dev_obj:
                        dev_obj = db.query(Device).filter(Device.name == str(device_id)).first()
                    target_dev_uuid = dev_obj.id if dev_obj else None

                    if need_query_rows and target_dev_uuid:
                        query = db.query(GatewayTelemetryHistory).filter(
                            GatewayTelemetryHistory.device_id == target_dev_uuid,
                            GatewayTelemetryHistory.deleted_at.is_(None)
                        )
                        if start_dt and end_dt:
                            s_utc = start_dt - timedelta(hours=7)
                            e_utc = end_dt - timedelta(hours=7)
                            s_date_str = start_dt.strftime("%Y-%m-%d")
                            e_date_str = end_dt.strftime("%Y-%m-%d")
                            prev_row = (
                                db.query(GatewayTelemetryHistory)
                                .filter(
                                    GatewayTelemetryHistory.device_id == target_dev_uuid,
                                    GatewayTelemetryHistory.deleted_at.is_(None),
                                    GatewayTelemetryHistory.recorded_at < s_utc
                                )
                                .order_by(GatewayTelemetryHistory.recorded_at.desc())
                                .first()
                            )
                            range_rows = (
                                db.query(GatewayTelemetryHistory)
                                .filter(
                                    GatewayTelemetryHistory.device_id == target_dev_uuid,
                                    GatewayTelemetryHistory.deleted_at.is_(None),
                                    GatewayTelemetryHistory.recorded_at >= s_utc,
                                    GatewayTelemetryHistory.recorded_at <= e_utc
                                )
                                .order_by(GatewayTelemetryHistory.recorded_at.desc())
                                .limit(1000)
                                .all()
                            )
                            range_rows.reverse()
                            rows = ([prev_row] if prev_row else []) + range_rows
                        else:
                            rows = query.order_by(GatewayTelemetryHistory.recorded_at.desc()).limit(1000).all()
                            rows.reverse()

                    if need_query_alerts and target_dev_uuid:
                        alert_q = db.query(GatewayIncidentAlert).filter(
                            GatewayIncidentAlert.device_id == target_dev_uuid,
                            GatewayIncidentAlert.deleted_at.is_(None)
                        )
                        if start_dt and end_dt:
                            s_utc = start_dt - timedelta(hours=7)
                            e_utc = end_dt - timedelta(hours=7)
                            alert_q = alert_q.filter(
                                (GatewayIncidentAlert.start_time >= s_utc) & (GatewayIncidentAlert.start_time <= e_utc)
                            )
                        alerts = alert_q.order_by(GatewayIncidentAlert.start_time.desc()).all()

                    self._db_available = True
                except Exception as e:
                    self._db_available = False
                    self._last_db_err_time = _time.time()
                    logger.debug(f"Error querying telemetry/alert history for {device_id}: {e}")
                finally:
                    try:
                        db.close()
                    except Exception:
                        pass

        device_offline_alerts = []
        if exclude_device_offline and alerts:
            device_offline_alerts = [
                a for a in alerts
                if self._is_generic_offline_alert(getattr(a, "description", ""))
            ]
            alerts = [
                a for a in alerts
                if not self._is_generic_offline_alert(getattr(a, "description", ""))
            ]

        kernel_uptime_sec = 0
        if live_payload:
            gw_sys = live_payload.get("gateway_system", {})
            kernel_uptime_sec = gw_sys.get("uptime_seconds", 0)
            if not kernel_uptime_sec:
                raw_up = gw_sys.get("uptime", "")
                try:
                    parts = raw_up.split()
                    h = 0
                    m = 0
                    for p in parts:
                        if p.endswith("h"):
                            h = int(p[:-1])
                        elif p.endswith("m"):
                            m = int(p[:-1])
                        elif p.endswith("d"):
                            h += int(p[:-1]) * 24
                    kernel_uptime_sec = h * 3600 + m * 60
                except Exception:
                    kernel_uptime_sec = 3600

        # Build authentic trouble events directly from GatewayIncidentAlert
        trouble_events: List[Dict[str, Any]] = []
        ev_no = 1

        for al in alerts:
            s_wib = al.start_time.replace(tzinfo=timezone.utc).astimezone(WIB) if al.start_time and al.start_time.tzinfo is None else (al.start_time.astimezone(WIB) if al.start_time else None)
            e_wib = al.end_time.replace(tzinfo=timezone.utc).astimezone(WIB) if al.end_time and al.end_time.tzinfo is None else (al.end_time.astimezone(WIB) if al.end_time else None)

            cat_label = "CPU - Modem" if al.metric == "cpu_modem" else ("Cellular Network" if al.metric == "cellular" else ("CCTV Recording" if al.metric == "recording" else "CPU - DVR"))

            if not s_wib or not e_wib or s_wib.date() == e_wib.date():
                st_str = _to_wib_str(al.start_time, fmt="%Y-%m-%d %H:%M:%S")
                et_str = _to_wib_str(al.end_time, fmt="%Y-%m-%d %H:%M:%S") if al.end_time else "Active"
                
                dur_m = round(al.duration_minutes or 0)
                if al.duration_minutes and al.duration_minutes > 0:
                    if dur_m >= 60:
                        dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m % 60 else f"{dur_m // 60}h"
                    else:
                        dur_str = f"{dur_m}m"
                elif al.duration_str:
                    dur_str = al.duration_str.replace("Menit", "m").replace("menit", "m").replace("Jam", "h").replace("jam", "h").replace("Detik", "s").replace("detik", "s").strip()
                else:
                    dur_str = "1m"

                date_key = s_wib.strftime("%Y-%m-%d") if s_wib else None
                desc_en = self._to_english_incident_desc(al.description, al.metric)
                ev_epoch = s_wib.timestamp() if s_wib else 0.0

                trouble_events.append({
                    "no": ev_no,
                    "start_time": st_str,
                    "end_time": et_str,
                    "duration": dur_str,
                    "duration_minutes": float(dur_m),
                    "category": cat_label,
                    "metric": al.metric,
                    "date_str": date_key,
                    "day_downtime_minutes": float(dur_m),
                    "title": desc_en,
                    "description": desc_en,
                    "cause": desc_en,
                    "reason": desc_en,
                    "status": "Resolved" if al.status == "RESOLVED" else "Active",
                    "telemetry_history_id": al.telemetry_history_id,
                    "_raw_dt": al.start_time,
                    "epoch": ev_epoch,
                })
                ev_no += 1
            else:
                # Alert crosses midnight: split cleanly per calendar day so each day's incident history aligns with its daily SLA breakdown
                cur_s = s_wib
                while cur_s < e_wib:
                    next_midnight = datetime(cur_s.year, cur_s.month, cur_s.day, 23, 59, 59, tzinfo=WIB)
                    next_day_start = datetime(cur_s.year, cur_s.month, cur_s.day, 0, 0, 0, tzinfo=WIB) + timedelta(days=1)
                    cur_e = min(e_wib, next_day_start)

                    dur_sec = max(60.0, (cur_e - cur_s).total_seconds())
                    dur_m = max(1.0, round(dur_sec / 60.0))
                    dur_int = int(round(dur_m))
                    if dur_int >= 60:
                        dur_str = f"{dur_int // 60}h {dur_int % 60}m" if dur_int % 60 else f"{dur_int // 60}h"
                    else:
                        dur_str = f"{dur_int}m"

                    display_end = min(e_wib, next_midnight)

                    desc_en = self._to_english_incident_desc(al.description, al.metric)
                    if desc_en:
                        desc_en = re.sub(r'for\s+\d+m', f'for {dur_int}m', desc_en, flags=re.IGNORECASE)
                        desc_en = re.sub(r'selama\s+\d+\s*Menit', f'selama {dur_int} Menit', desc_en, flags=re.IGNORECASE)

                    trouble_events.append({
                        "no": ev_no,
                        "start_time": cur_s.strftime("%Y-%m-%d %H:%M:%S"),
                        "end_time": display_end.strftime("%Y-%m-%d %H:%M:%S"),
                        "duration": dur_str,
                        "duration_minutes": float(dur_m),
                        "category": cat_label,
                        "metric": al.metric,
                        "date_str": cur_s.strftime("%Y-%m-%d"),
                        "day_downtime_minutes": float(dur_m),
                        "title": desc_en,
                        "description": desc_en,
                        "cause": desc_en,
                        "reason": desc_en,
                        "status": "Resolved" if al.status == "RESOLVED" else "Active",
                        "telemetry_history_id": al.telemetry_history_id,
                        "_raw_dt": cur_s,
                        "epoch": cur_s.timestamp(),
                    })
                    ev_no += 1
                    cur_s = next_day_start

        # Augment / extract real incident alerts from telemetry logs and active recording status
        if live_payload:
            logs = live_payload.get("recent_system_logs", [])
            if isinstance(logs, str):
                logs = logs.strip().split("\n")
            fb_no = len(trouble_events) + 1
            seen_events = {(ev.get("start_time"), ev.get("metric")) for ev in trouble_events}

            # Determine configured camera channels to filter out spurious logs for uninstalled camera ports (e.g. Ch 3, 4)
            conf_cam_ids = set()
            raw_c_list = live_payload.get("nvr_surveillance", {}).get("cameras", {}).get("camera_list", [])
            prop_c = (live_payload.get("property") or {}).get("selected_cameras")
            tot_c_cfg = (live_payload.get("property") or {}).get("total_cameras")
            if prop_c and isinstance(prop_c, list) and len(prop_c) > 0:
                conf_cam_ids = {str(x) for x in prop_c}
            elif tot_c_cfg:
                conf_cam_ids = {str(i + 1) for i in range(int(tot_c_cfg))}
            elif raw_c_list:
                real_c = [c for c in raw_c_list if not (c.get("enabled") is False and (c.get("resolution") == "NO VIDEO" or c.get("resolution_raw") == "NO VIDEO"))]
                if real_c and len(real_c) < len(raw_c_list):
                    conf_cam_ids = {str(c.get("id")) for c in real_c if c.get("id") is not None}

            earliest_not_rec_dt = None

            for line in logs:
                line_str = str(line)
                m = re.search(r'\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]', line_str)
                if not m:
                    continue
                ts_str = m.group(1)
                metric = None
                desc = None
                category = None

                if "[MODEM-CPU: TERPUTUS]" in line_str or "[MQTT FAIL]" in line_str:
                    metric = "cpu_modem"
                    category = "CPU - Modem"
                    desc = "Modem USB Port Communication Lost"
                elif "[SIM: N/A" in line_str or "[SIM: TIDAK TERDETEKSI]" in line_str or "[SIM: DICABUT]" in line_str or "CSQ 99" in line_str or "Koneksi Jaringan Seluler Terputus" in line_str:
                    metric = "cellular"
                    category = "Cellular Network"
                    desc = "Cellular Network Connection Disconnected"
                elif "[NVR-CPU: TERPUTUS]" in line_str or "NVR: OFFLINE" in line_str or "Komunikasi Gateway CPU ke NVR" in line_str:
                    metric = "cpu_dvr"
                    category = "CPU - DVR"
                    desc = "Gateway CPU to NVR Communication Lost"
                elif "NVR RECORDING:" in line_str and "NOT_RECORD" in line_str:
                    metric = "recording"
                    category = "CCTV Recording"
                    rec_m = re.search(r'NVR\s+RECORDING:\s*\((.*?)\)', line_str, re.IGNORECASE)
                    if rec_m:
                        all_not_rec = [part.split(":")[0].strip() for part in rec_m.group(1).split(",") if "NOT_RECORD" in part.upper()]
                        # Filter to only configured cameras
                        if conf_cam_ids:
                            not_rec_cams = [c for c in all_not_rec if re.search(r'\b(?:CAMERA|KAMERA)\s*(\d+)', c, re.I) and re.search(r'\b(?:CAMERA|KAMERA)\s*(\d+)', c, re.I).group(1) in conf_cam_ids]
                        else:
                            not_rec_cams = all_not_rec

                        if not_rec_cams:
                            desc = f"CCTV Video Recording Stopped ({len(not_rec_cams)} Channels NOT_RECORD)"
                        else:
                            continue
                    else:
                        desc = "CCTV Camera Video Recording Inactive (NOT_RECORD)"
                elif "Kamera #" in line_str and ("terputus" in line_str or "NO VIDEO" in line_str or "mati" in line_str):
                    cam_m = re.search(r'Kamera\s*#(\d+)', line_str)
                    if cam_m and conf_cam_ids and cam_m.group(1) not in conf_cam_ids:
                        continue
                    metric = "recording"
                    category = "CCTV Recording"
                    cam_id = f"Camera #{cam_m.group(1)}" if cam_m else "Camera"
                    desc = f"{cam_id} Not Recording / No Video"
                elif "TIDAK MASUK ke Harddisk" in line_str or "READ-ONLY" in line_str or "Bad Sector" in line_str:
                    metric = "recording"
                    category = "CCTV Recording"
                    desc = "Camera Recording Storage Error / Harddisk Issue"
                elif "perekaman" in line_str.lower() and ("terhenti" in line_str.lower() or "berhenti" in line_str.lower() or "tidak merekam" in line_str.lower()):
                    metric = "recording"
                    category = "CCTV Recording"
                    desc = "CCTV Continuous Recording Halted"
                elif "Tegangan listrik" in line_str or "drop" in line_str.lower() or "undervoltage" in line_str.lower():
                    metric = "cpu_modem"
                    category = "CPU - Modem"
                    desc = "Power Voltage Drop / Brownout"

                if metric == "recording" and not earliest_not_rec_dt:
                    try:
                        earliest_not_rec_dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                    except Exception:
                        pass

                if metric and desc:
                    dedup_key = (ts_str, metric)
                    if dedup_key in seen_events:
                        continue
                    seen_events.add(dedup_key)
                    try:
                        log_dt = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                        if start_dt and end_dt:
                            if log_dt < start_dt or log_dt > end_dt:
                                continue
                        date_key = ts_str.split(" ")[0]
                        trouble_events.append({
                            "no": fb_no,
                            "start_time": ts_str,
                            "end_time": (log_dt + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"),
                            "duration": "1m",
                            "duration_minutes": 1.0,
                            "category": category,
                            "metric": metric,
                            "date_str": date_key,
                            "day_downtime_minutes": 1.0,
                            "title": desc,
                            "description": desc,
                            "cause": desc,
                            "reason": desc,
                            "status": "Resolved",
                            "telemetry_history_id": None,
                            "_raw_dt": log_dt,
                            "epoch": log_dt.timestamp(),
                        })
                        fb_no += 1
                    except Exception:
                        pass

            # Check for Historical & Ongoing Recording Outages from Single Source of Truth
            # (stitched gateway_telemetry_history.nvr_recording == False spans + NVR active_alerts/latest_record_time)
            now_wib_rec = datetime.now(timezone.utc).astimezone(WIB)
            rec_hist_spans, active_rec_hist_start = self._get_recording_outage_spans(
                device_id=device_id,
                start_dt=start_dt,
                end_dt=end_dt,
                live_payload=live_payload,
                now_wib=now_wib_rec,
            )
            effective_fallback_start = active_rec_hist_start or earliest_not_rec_dt
            active_rec_stalls = self._extract_active_recording_stalls(
                live_payload=live_payload,
                now_wib=now_wib_rec,
                fallback_start_dt=effective_fallback_start,
            )
            earliest_active_stall_dt: Optional[datetime] = None
            if active_rec_stalls:
                earliest_active_stall_dt = min(st["start_dt"] for st in active_rec_stalls if st.get("start_dt"))
                existing_active_rec_titles = {
                    ev.get("title")
                    for ev in trouble_events
                    if ev.get("metric") == "recording" and ev.get("status") == "Active"
                }
                for st in active_rec_stalls:
                    if st["title"] in existing_active_rec_titles:
                        continue
                    existing_active_rec_titles.add(st["title"])
                    st_dt = st["start_dt"]
                    trouble_events.append({
                        "no": len(trouble_events) + 1,
                        "start_time": st_dt.strftime("%Y-%m-%d %H:%M:%S"),
                        "end_time": "Now (Ongoing)",
                        "duration": st["duration"],
                        "duration_minutes": st["duration_minutes"],
                        "category": "CCTV Recording",
                        "metric": "recording",
                        "date_str": st_dt.strftime("%Y-%m-%d"),
                        "day_downtime_minutes": st["duration_minutes"],
                        "title": st["title"],
                        "description": st["description"],
                        "cause": st["description"],
                        "reason": st["description"],
                        "status": "Active",
                        "telemetry_history_id": None,
                        "_raw_dt": st_dt,
                        "epoch": st_dt.timestamp(),
                    })

            # Emit resolved historical recording outage spans (split per day so Daily Breakdown == Incident History 100%)
            if rec_hist_spans:
                # Build cpu_dvr alert windows so we don't duplicate NVR: OFFLINE windows as standalone recording incidents
                dvr_alert_wins: List[Tuple[datetime, datetime]] = []
                for a in (alerts or []):
                    if a.metric == "cpu_dvr" and a.start_time:
                        if exclude_device_offline and self._is_generic_offline_alert(a.description):
                            continue
                        a_s = a.start_time.astimezone(WIB) if a.start_time.tzinfo else a.start_time.replace(tzinfo=timezone.utc).astimezone(WIB)
                        a_e = (a.end_time.astimezone(WIB) if a.end_time.tzinfo else a.end_time.replace(tzinfo=timezone.utc).astimezone(WIB)) if a.end_time else now_wib_rec
                        if a_e > a_s:
                            dvr_alert_wins.append((a_s, a_e))

                for sp_s, sp_e, sp_is_active in rec_hist_spans:
                    eff_e = sp_e
                    if sp_is_active and earliest_active_stall_dt:
                        # Active tail is already represented by active_rec_stalls; only emit earlier portion if > 15m
                        if (earliest_active_stall_dt - sp_s).total_seconds() > 900:
                            eff_e = earliest_active_stall_dt
                        else:
                            continue
                    elif sp_is_active and active_rec_stalls:
                        continue

                    if eff_e <= sp_s:
                        continue
                    # Skip if fully covered by a cpu_dvr offline alert
                    if any(a_s <= sp_s and a_e >= eff_e for a_s, a_e in dvr_alert_wins):
                        continue

                    cur_s = sp_s
                    while cur_s < eff_e:
                        next_midnight = datetime(cur_s.year, cur_s.month, cur_s.day, 23, 59, 59, tzinfo=WIB)
                        next_day_start = datetime(cur_s.year, cur_s.month, cur_s.day, 0, 0, 0, tzinfo=WIB) + timedelta(days=1)
                        cur_e = min(eff_e, next_day_start)
                        disp_e = min(eff_e, next_midnight)
                        dur_sec = max(60.0, (cur_e - cur_s).total_seconds())
                        dur_m = max(1, int(round(dur_sec / 60.0)))
                        dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                        trouble_events.append({
                            "no": len(trouble_events) + 1,
                            "start_time": cur_s.strftime("%Y-%m-%d %H:%M:%S"),
                            "end_time": disp_e.strftime("%Y-%m-%d %H:%M:%S"),
                            "duration": dur_str,
                            "duration_minutes": float(dur_m),
                            "category": "CCTV Recording",
                            "metric": "recording",
                            "date_str": cur_s.strftime("%Y-%m-%d"),
                            "day_downtime_minutes": float(dur_m),
                            "title": "CCTV Video Recording Stopped",
                            "description": "CCTV video stream stopped writing to NVR hard drive.",
                            "cause": "CCTV video stream stopped writing to NVR hard drive.",
                            "reason": "CCTV video stream stopped writing to NVR hard drive.",
                            "status": "Resolved",
                            "telemetry_history_id": None,
                            "_raw_dt": cur_s,
                            "epoch": cur_s.timestamp(),
                        })
                        cur_s = next_day_start

        # If gateway has stopped sending telemetry (> GAP_THRESHOLD_SECONDS / 10m), ensure daily Active offline events exist
        now_wib_ev = datetime.now(timezone.utc).astimezone(WIB)
        last_seen_ev = self._resolve_last_seen_wib(live_payload=live_payload, rows=rows)
        if not exclude_device_offline and last_seen_ev and (now_wib_ev - last_seen_ev).total_seconds() > GAP_THRESHOLD_SECONDS:
            p_start_wib = start_dt.replace(tzinfo=WIB) if (start_dt and start_dt.tzinfo is None) else (start_dt.astimezone(WIB) if start_dt else last_seen_ev)
            p_end_wib = end_dt.replace(tzinfo=WIB) if (end_dt and end_dt.tzinfo is None) else (end_dt.astimezone(WIB) if end_dt else now_wib_ev)
            gap_s = max(last_seen_ev, p_start_wib)
            gap_e = min(now_wib_ev, p_end_wib)
            if gap_e > gap_s:
                last_seen_label = last_seen_ev.strftime("%d %b %Y %H:%M:%S WIB")
                existing_active = {
                    (ev.get("metric"), ev.get("date_str"))
                    for ev in trouble_events
                    if ev.get("status") == "Active"
                }
                cur_s = gap_s
                while cur_s < gap_e:
                    next_midnight = datetime(cur_s.year, cur_s.month, cur_s.day, 23, 59, 59, tzinfo=WIB)
                    next_day_start = datetime(cur_s.year, cur_s.month, cur_s.day, 0, 0, 0, tzinfo=WIB) + timedelta(days=1)
                    cur_e = min(gap_e, next_day_start)
                    display_end = min(gap_e, next_midnight)
                    dur_sec = max(60.0, (cur_e - cur_s).total_seconds())
                    dur_m = max(1, int(round(dur_sec / 60.0)))
                    dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                    d_key = cur_s.strftime("%Y-%m-%d")
                    end_disp = "Now" if cur_e >= gap_e and gap_e >= (now_wib_ev - timedelta(minutes=2)) else display_end.strftime("%Y-%m-%d %H:%M:%S")
                    for m_key, c_lbl in [("cpu_modem", "CPU - Modem"), ("cellular", "Cellular Network"), ("cpu_dvr", "CPU - DVR")]:
                        if (m_key, d_key) in existing_active:
                            continue
                        desc = f"Gateway Offline / Telemetry Stopped (No data since {last_seen_label})"
                        trouble_events.append({
                            "no": len(trouble_events) + 1,
                            "start_time": cur_s.strftime("%Y-%m-%d %H:%M:%S"),
                            "end_time": end_disp,
                            "duration": dur_str,
                            "duration_minutes": float(dur_m),
                            "category": c_lbl,
                            "metric": m_key,
                            "date_str": d_key,
                            "day_downtime_minutes": float(dur_m),
                            "title": desc,
                            "description": desc,
                            "cause": desc,
                            "reason": desc,
                            "status": "Active",
                            "telemetry_history_id": None,
                            "_raw_dt": cur_s,
                            "epoch": cur_s.timestamp(),
                        })
                    cur_s = next_day_start

        # Helper to deduplicate redundant 1m log snippets, merge overlapping/contiguous intervals per metric+date, and sort descending
        def _finalize_trouble_events(events_list):
            active_windows = [
                (ev.get("metric"), ev.get("epoch"))
                for ev in events_list
                if ev.get("status") == "Active" and ev.get("epoch")
            ]
            cleaned = []
            for ev in events_list:
                if exclude_device_offline and self._is_generic_offline_alert(ev.get("title") or ev.get("description")):
                    continue
                if ev.get("status") == "Resolved" and ev.get("duration") == "1m":
                    ev_epoch = ev.get("epoch")
                    ev_metric = ev.get("metric")
                    if any(m == ev_metric and ev_epoch and ev_epoch >= act_epoch - 60.0 for m, act_epoch in active_windows):
                        continue
                cleaned.append(ev)

            # Merge overlapping / contiguous resolved intervals of the same (metric, date_str)
            def _parse_ts(ts_str):
                s_txt = str(ts_str or "").strip()
                if len(s_txt) >= 19 and s_txt[4] == "-":
                    try:
                        return datetime.strptime(s_txt[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB)
                    except Exception:
                        return None
                return None

            grouped = {}
            passthrough = []
            for ev in cleaned:
                s_dt = _parse_ts(ev.get("start_time"))
                e_dt = _parse_ts(ev.get("end_time"))
                if s_dt and e_dt and ev.get("status") != "Active":
                    g_key = (ev.get("metric") or "", ev.get("date_str") or s_dt.strftime("%Y-%m-%d"))
                    grouped.setdefault(g_key, []).append((s_dt, e_dt, ev))
                else:
                    passthrough.append(ev)

            merged_events = list(passthrough)
            for _g_key, items in grouped.items():
                items.sort(key=lambda x: (x[0], x[1]))
                cur_s, cur_e, cur_ev = items[0][0], items[0][1], dict(items[0][2])
                for nxt_s, nxt_e, nxt_ev in items[1:]:
                    if nxt_s <= cur_e:
                        if nxt_e > cur_e:
                            cur_e = nxt_e
                        # Prefer richer description if available
                        if not cur_ev.get("telemetry_history_id") and nxt_ev.get("telemetry_history_id"):
                            cur_ev["telemetry_history_id"] = nxt_ev["telemetry_history_id"]
                    else:
                        dur_m = max(1, int(round((cur_e - cur_s).total_seconds() / 60.0)))
                        dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                        cur_ev["start_time"] = cur_s.strftime("%Y-%m-%d %H:%M:%S")
                        cur_ev["end_time"] = cur_e.strftime("%Y-%m-%d %H:%M:%S")
                        cur_ev["duration"] = dur_str
                        cur_ev["duration_minutes"] = float(dur_m)
                        cur_ev["day_downtime_minutes"] = float(dur_m)
                        cur_ev["epoch"] = cur_s.timestamp()
                        cur_ev["_raw_dt"] = cur_s
                        merged_events.append(cur_ev)
                        cur_s, cur_e, cur_ev = nxt_s, nxt_e, dict(nxt_ev)

                dur_m = max(1, int(round((cur_e - cur_s).total_seconds() / 60.0)))
                dur_str = f"{dur_m // 60}h {dur_m % 60}m" if dur_m >= 60 and dur_m % 60 else (f"{dur_m // 60}h" if dur_m >= 60 else f"{dur_m}m")
                cur_ev["start_time"] = cur_s.strftime("%Y-%m-%d %H:%M:%S")
                cur_ev["end_time"] = cur_e.strftime("%Y-%m-%d %H:%M:%S")
                cur_ev["duration"] = dur_str
                cur_ev["duration_minutes"] = float(dur_m)
                cur_ev["day_downtime_minutes"] = float(dur_m)
                cur_ev["epoch"] = cur_s.timestamp()
                cur_ev["_raw_dt"] = cur_s
                merged_events.append(cur_ev)

            def _safe_sort_dt(item):
                raw_dt = item.get("_raw_dt")
                if raw_dt is None:
                    return datetime.min.replace(tzinfo=timezone.utc)
                if hasattr(raw_dt, "tzinfo") and raw_dt.tzinfo is not None:
                    return raw_dt.astimezone(timezone.utc)
                return raw_dt.replace(tzinfo=timezone.utc)

            merged_events.sort(key=_safe_sort_dt, reverse=True)
            for idx, ev in enumerate(merged_events, 1):
                ev["no"] = idx
                ev.pop("_raw_dt", None)
            return merged_events

        if not rows:
            trouble_events = _finalize_trouble_events(trouble_events)
            obs_sec = max(3600, kernel_uptime_sec)
            m_ok, net_ok, dvr_ok, rec_ok = self.evaluate_record_status(live_payload)

            gw_up_str = self._format_duration(obs_sec) if m_ok else "0m"
            gw_off_str = "0m" if m_ok else self._format_duration(obs_sec)
            gw_sr = 100.0 if m_ok else 0.0

            net_up_str = self._format_duration(obs_sec) if net_ok else "0m"
            net_off_str = "0m" if net_ok else self._format_duration(obs_sec)
            net_sr = 100.0 if net_ok else 0.0

            dvr_comm_up_str = self._format_duration(obs_sec) if dvr_ok else "0m"
            dvr_comm_off_str = "0m" if dvr_ok else self._format_duration(obs_sec)
            dvr_comm_sr = 100.0 if dvr_ok else 0.0

            rec_up_str = self._format_duration(obs_sec) if rec_ok else "0m"
            rec_off_str = "0m" if rec_ok else self._format_duration(obs_sec)
            rec_sr = 100.0 if rec_ok else 0.0

            daily_breakdown, daily_summary = self.calculate_daily_breakdown(
                start_dt=start_dt,
                end_dt=end_dt,
                alerts=alerts,
                rows=rows,
                target_sla_pct=98.0,
                live_payload=live_payload,
                kernel_uptime_sec=kernel_uptime_sec,
                first_seen_dt=self._get_device_period_first_seen_wib(device_id, start_dt, end_dt),
                exclude_device_offline=exclude_device_offline,
                device_id=device_id,
                device_offline_alerts=device_offline_alerts,
            )

            if daily_summary and daily_summary.get("total_obs_min") is not None:
                obs_sec = daily_summary["total_obs_min"] * 60.0
                gw_up_str = self._format_duration(daily_summary["total_cpu_modem_uptime_min"] * 60.0)
                gw_off_str = self._format_duration(daily_summary["total_cpu_modem_downtime_min"] * 60.0)
                gw_sr = daily_summary["avg_cpu_modem_success_rate"]
                net_up_str = self._format_duration(daily_summary["total_cellular_uptime_min"] * 60.0)
                net_off_str = self._format_duration(daily_summary["total_cellular_downtime_min"] * 60.0)
                net_sr = daily_summary["avg_cellular_success_rate"]
                dvr_comm_up_str = self._format_duration(daily_summary.get("total_cpu_dvr_uptime_min", 0) * 60.0)
                dvr_comm_off_str = self._format_duration(daily_summary.get("total_cpu_dvr_downtime_min", 0) * 60.0)
                dvr_comm_sr = daily_summary.get("avg_cpu_dvr_success_rate", 100.0)
                rec_up_str = self._format_duration(daily_summary.get("total_rec_uptime_min", 0) * 60.0)
                rec_off_str = self._format_duration(daily_summary.get("total_rec_downtime_min", 0) * 60.0)
                rec_sr = daily_summary.get("avg_rec_success_rate", 100.0)

            cpu_trend, ram_trend, sd_trend, health_stats = self._extract_minute_health_trends(rows=rows, live_payload=live_payload)

            live_t = 42
            if live_payload:
                raw_t = (
                    live_payload.get("modem_usb", {}).get("temperature_c")
                    or live_payload.get("cellular_sim", {}).get("temperature_c")
                    or live_payload.get("connectivity", {}).get("temperature_celsius")
                    or live_payload.get("gateway_system", {}).get("cpu", {}).get("temperature_c")
                )
                if raw_t is not None:
                    try:
                        live_t = int(round(float(raw_t)))
                    except Exception:
                        live_t = 42

            live_rsrp = -85
            if live_payload:
                csq_v = live_payload.get("cellular_sim", {}).get("signal", {}).get("csq")
                if csq_v is not None:
                    try:
                        csq_f = float(csq_v)
                        live_rsrp = int(round(-(113 - 2 * csq_f))) if csq_f > 0 else -115
                    except Exception:
                        live_rsrp = -85

            res = {
                "period_hours_str": f"({round(obs_sec / 3600, 1)} hrs)",
                "observation_seconds": obs_sec,

                # Legacy & CPU - Modem metrics
                "gateway_uptime_str": gw_up_str,
                "gateway_offline_str": gw_off_str,
                "gateway_sla_pct": gw_sr,
                "cpu_modem_uptime_str": gw_up_str,
                "cpu_modem_offline_str": gw_off_str,
                "cpu_modem_success_rate": gw_sr,

                # Network Connection metrics
                "cellular_uptime_str": net_up_str,
                "cellular_offline_str": net_off_str,
                "cellular_sla_pct": net_sr,
                "network_uptime_str": net_up_str,
                "network_offline_str": net_off_str,
                "network_success_rate": net_sr,

                # CPU – DVR Communication metrics
                "cpu_dvr_uptime_str": dvr_comm_up_str,
                "cpu_dvr_offline_str": dvr_comm_off_str,
                "cpu_dvr_success_rate": dvr_comm_sr,

                # Recording Uptime (DVR Video Recording)
                "dvr_uptime_str": rec_up_str,
                "dvr_offline_str": rec_off_str,
                "dvr_sla_pct": rec_sr,

                "trouble_events": trouble_events,
                "timeline_tracks": [
                    {"track_name": "Gateway", "segments": [{"status": "online" if m_ok else "offline", "start_pct": 0, "width_pct": 100, "label": "Online" if m_ok else "Disconnected", "period": "Live"}]},
                    {"track_name": "Cellular", "segments": [{"status": "online" if net_ok else "offline", "start_pct": 0, "width_pct": 100, "label": "Online" if net_ok else "No Signal/SIM", "period": "Live"}]},
                    {"track_name": "DVR", "segments": [{"status": "online" if dvr_ok else "offline", "start_pct": 0, "width_pct": 100, "label": "Connected" if dvr_ok else "Offline", "period": "Live"}]},
                ],
                "avg_temp": live_t,
                "min_temp": live_t,
                "max_temp": live_t,
                "avg_rsrp": live_rsrp,
                "avg_ping": round(float(live_payload.get("cellular_sim", {}).get("data_traffic", {}).get("ping_ms")), 1) if (live_payload and live_payload.get("cellular_sim", {}).get("data_traffic", {}).get("ping_ms") is not None) else None,
                "cpu_trend": cpu_trend,
                "ram_trend": ram_trend,
                "sd_trend": sd_trend,
                "daily_breakdown": daily_breakdown,
                "daily_summary": daily_summary,
            }
            res.update(health_stats)
            if not hasattr(self, "_sla_mem_cache"):
                self._sla_mem_cache = {}
            self._sla_mem_cache[cache_key] = (now_ts, res)
            return res

        first_time = rows[0].recorded_at
        last_time = rows[-1].recorded_at
        delta_span = max(60.0, (last_time - first_time).total_seconds())

        total_obs_sec = max(delta_span, float(kernel_uptime_sec), 3600.0)

        gw_downtime_sec = 0.0
        cellular_downtime_sec = 0.0
        dvr_downtime_sec = 0.0
        rec_downtime_sec = 0.0

        raw_gw_segments: List[Dict[str, Any]] = []

        for i in range(len(rows) - 1):
            curr_r = rows[i]
            next_r = rows[i + 1]
            gap_sec = (next_r.recorded_at - curr_r.recorded_at).total_seconds()

            curr_time_str = _to_wib_str(curr_r.recorded_at)
            next_time_str = _to_wib_str(next_r.recorded_at)

            m_up, n_up, d_up, r_rec = self.evaluate_record_status(
                curr_r.raw_payload,
                curr_r.sim_status,
                curr_r.signal_csq,
                curr_r.nvr_status,
                curr_r.nvr_recording
            )

            if not m_up:
                gw_downtime_sec += gap_sec
                raw_gw_segments.append({"status": "offline", "duration": gap_sec, "label": "Modem-CPU Disconnected", "period": f"{curr_time_str} - {next_time_str}"})
            else:
                raw_gw_segments.append({"status": "online", "duration": gap_sec, "label": "Online Normal", "period": f"{curr_time_str} - {next_time_str}"})

            if not n_up:
                cellular_downtime_sec += gap_sec

            if not d_up:
                dvr_downtime_sec += gap_sec

            if not r_rec:
                rec_downtime_sec += gap_sec

        gw_uptime_sec = max(0.0, total_obs_sec - gw_downtime_sec)
        cellular_uptime_sec = max(0.0, total_obs_sec - cellular_downtime_sec)
        dvr_uptime_sec = max(0.0, total_obs_sec - dvr_downtime_sec)
        rec_uptime_sec = max(0.0, total_obs_sec - rec_downtime_sec)

        gw_sla = round(max(0.0, min(100.0, (gw_uptime_sec / total_obs_sec) * 100.0)), 1)
        cellular_sla = round(max(0.0, min(100.0, (cellular_uptime_sec / total_obs_sec) * 100.0)), 1)
        dvr_sla = round(max(0.0, min(100.0, (dvr_uptime_sec / total_obs_sec) * 100.0)), 1)
        rec_sla = round(max(0.0, min(100.0, (rec_uptime_sec / total_obs_sec) * 100.0)), 1)

        timeline_segments = []
        if raw_gw_segments:
            tot_seg_dur = sum(s["duration"] for s in raw_gw_segments)
            curr_pct = 0.0
            for s in raw_gw_segments[:12]:
                w = round((s["duration"] / tot_seg_dur) * 100.0, 1) if tot_seg_dur > 0 else 100.0
                timeline_segments.append({
                    "status": s["status"],
                    "start_pct": round(curr_pct, 1),
                    "width_pct": max(2.0, w),
                    "label": s["label"],
                    "period": s["period"],
                })
                curr_pct += w
        else:
            timeline_segments = [
                {"status": "online", "start_pct": 0, "width_pct": 100.0, "label": "Online Normal", "period": f"{_to_wib_str(first_time)} - Present"}
            ]

        timeline_tracks = [
            {"track_name": "Gateway", "segments": timeline_segments},
            {"track_name": "Cellular", "segments": [
                {"status": "online" if cellular_sla >= 90 else "offline", "start_pct": 0, "width_pct": 100.0, "label": f"Cellular ({cellular_sla}%)", "period": "Observation Period"}
            ]},
            {"track_name": "DVR", "segments": [
                {"status": "online" if dvr_sla >= 90 else "offline", "start_pct": 0, "width_pct": 100.0, "label": f"DVR/NVR ({dvr_sla}%)", "period": "Observation Period"}
            ]},
        ]

        # Collect trend points from real minute system logs or telemetry rows
        cpu_trend, ram_trend, sd_trend, health_stats = self._extract_minute_health_trends(rows=rows, live_payload=live_payload)

        # Deduplicate: if an Active incident exists for a metric (e.g. recording),
        # drop redundant 1-minute log snippet events that fall within the active outage window
        active_windows = [
            (ev.get("metric"), ev.get("epoch"))
            for ev in trouble_events
            if ev.get("status") == "Active" and ev.get("epoch")
        ]
        if active_windows:
            cleaned_events = []
            for ev in trouble_events:
                if ev.get("status") == "Resolved" and ev.get("duration") == "1m":
                    ev_epoch = ev.get("epoch")
                    ev_metric = ev.get("metric")
                    if any(m == ev_metric and ev_epoch and ev_epoch >= act_epoch - 60.0 for m, act_epoch in active_windows):
                        continue
                cleaned_events.append(ev)
            trouble_events = cleaned_events

        # Urutkan trouble events secara kronologis menurun (kejadian terbaru nomor 1 di atas)
        def _safe_sort_dt(item):
            raw_dt = item.get("_raw_dt")
            if raw_dt is None:
                return datetime.min.replace(tzinfo=timezone.utc)
            if hasattr(raw_dt, "tzinfo") and raw_dt.tzinfo is not None:
                return raw_dt.astimezone(timezone.utc)
            return raw_dt.replace(tzinfo=timezone.utc)

        trouble_events.sort(key=_safe_sort_dt, reverse=True)
        for idx, ev in enumerate(trouble_events, 1):
            ev["no"] = idx
            ev.pop("_raw_dt", None)


        valid_temps = [r.temperature_c for r in rows if r.temperature_c is not None]
        avg_temp_val = int(round(sum(valid_temps) / len(valid_temps))) if valid_temps else 42
        min_temp_val = round(min(valid_temps), 1) if valid_temps else None
        max_temp_val = round(max(valid_temps), 1) if valid_temps else None

        valid_csqs = [r.signal_csq for r in rows if r.signal_csq is not None and r.signal_csq > 0]
        if valid_csqs:
            avg_csq_val = sum(valid_csqs) / len(valid_csqs)
            avg_rsrp_val = int(round(-(113 - 2 * avg_csq_val)))
        else:
            avg_rsrp_val = -85

        valid_pings = []
        for r in rows:
            if r.raw_payload and isinstance(r.raw_payload, dict):
                p = r.raw_payload.get("cellular_sim", {}).get("data_traffic", {}).get("ping_ms")
                if p is not None:
                    try:
                        valid_pings.append(float(p))
                    except (ValueError, TypeError):
                        pass
        if not valid_pings and live_payload:
            p = live_payload.get("cellular_sim", {}).get("data_traffic", {}).get("ping_ms")
            if p is not None:
                try:
                    valid_pings.append(float(p))
                except (ValueError, TypeError):
                    pass
        avg_ping_val = round(sum(valid_pings) / len(valid_pings), 1) if valid_pings else None

        daily_breakdown, daily_summary = self.calculate_daily_breakdown(
            start_dt=start_dt,
            end_dt=end_dt,
            alerts=alerts,
            rows=rows,
            target_sla_pct=98.0,
            live_payload=live_payload,
            kernel_uptime_sec=kernel_uptime_sec,
            first_seen_dt=self._get_device_period_first_seen_wib(device_id, start_dt, end_dt),
            exclude_device_offline=exclude_device_offline,
            device_id=device_id,
            device_offline_alerts=device_offline_alerts,
        )

        if daily_summary and daily_summary.get("total_obs_min") is not None:
            total_obs_sec = daily_summary["total_obs_min"] * 60.0
            gw_uptime_sec = daily_summary["total_cpu_modem_uptime_min"] * 60.0
            gw_downtime_sec = daily_summary["total_cpu_modem_downtime_min"] * 60.0
            gw_sla = daily_summary["avg_cpu_modem_success_rate"]

            cellular_uptime_sec = daily_summary["total_cellular_uptime_min"] * 60.0
            cellular_downtime_sec = daily_summary["total_cellular_downtime_min"] * 60.0
            cellular_sla = daily_summary["avg_cellular_success_rate"]

            dvr_uptime_sec = daily_summary.get("total_cpu_dvr_uptime_min", gw_uptime_sec / 60.0) * 60.0
            dvr_downtime_sec = daily_summary.get("total_cpu_dvr_downtime_min", gw_downtime_sec / 60.0) * 60.0
            dvr_sla = daily_summary.get("avg_cpu_dvr_success_rate", gw_sla)

            rec_uptime_sec = daily_summary.get("total_rec_uptime_min", dvr_uptime_sec / 60.0) * 60.0
            rec_downtime_sec = daily_summary.get("total_rec_downtime_min", dvr_downtime_sec / 60.0) * 60.0
            rec_sla = daily_summary.get("avg_rec_success_rate", dvr_sla)

        result = {
            "period_hours_str": f"({round(total_obs_sec / 3600, 1)} hrs)",
            "observation_seconds": total_obs_sec,

            # Legacy & CPU - Modem metrics
            "gateway_uptime_str": self._format_duration(gw_uptime_sec),
            "gateway_offline_str": self._format_duration(gw_downtime_sec),
            "gateway_sla_pct": gw_sla,
            "cpu_modem_uptime_str": self._format_duration(gw_uptime_sec),
            "cpu_modem_offline_str": self._format_duration(gw_downtime_sec),
            "cpu_modem_success_rate": gw_sla,

            # Network Connection metrics
            "cellular_uptime_str": self._format_duration(cellular_uptime_sec),
            "cellular_offline_str": self._format_duration(cellular_downtime_sec),
            "cellular_sla_pct": cellular_sla,
            "network_uptime_str": self._format_duration(cellular_uptime_sec),
            "network_offline_str": self._format_duration(cellular_downtime_sec),
            "network_success_rate": cellular_sla,

            # CPU – DVR Communication metrics
            "cpu_dvr_uptime_str": self._format_duration(dvr_uptime_sec),
            "cpu_dvr_offline_str": self._format_duration(dvr_downtime_sec),
            "cpu_dvr_success_rate": dvr_sla,

            # Recording Uptime (DVR Video Recording)
            "dvr_uptime_str": self._format_duration(rec_uptime_sec),
            "dvr_offline_str": self._format_duration(rec_downtime_sec),
            "dvr_sla_pct": rec_sla,

            "avg_temp": avg_temp_val,
            "min_temp": min_temp_val,
            "max_temp": max_temp_val,
            "avg_rsrp": avg_rsrp_val,
            "avg_ping": avg_ping_val,
            "trouble_events": trouble_events,
            "timeline_tracks": timeline_tracks,
            "cpu_trend": cpu_trend,
            "ram_trend": ram_trend,
            "sd_trend": sd_trend,
            "daily_breakdown": daily_breakdown,
            "daily_summary": daily_summary,
        }
        result.update(health_stats)

        if not hasattr(self, "_sla_mem_cache"):
            self._sla_mem_cache = {}
        self._sla_mem_cache[cache_key] = (now_ts, result)
        return result

    def _get_device_first_seen_wib(self, device_id: str) -> Optional[datetime]:
        """Returns the earliest recorded_at timestamp (WIB) in GatewayTelemetryHistory for a device (5m cached)."""
        import time as _time
        now_ts = _time.time()
        cache_ts = getattr(self, "_first_seen_cache_ts", 0.0)
        if not hasattr(self, "_first_seen_cache") or (now_ts - cache_ts) >= 300.0:
            new_map: Dict[str, datetime] = {}
            db = None
            try:
                from sqlalchemy import func
                from app.models.gateway_models import Device
                db = SessionLocal()
                rows = (
                    db.query(Device.id, Device.name, func.min(GatewayTelemetryHistory.recorded_at))
                    .join(GatewayTelemetryHistory, GatewayTelemetryHistory.device_id == Device.id)
                    .filter(GatewayTelemetryHistory.deleted_at.is_(None))
                    .group_by(Device.id, Device.name)
                    .all()
                )
                for d_uuid, d_name, min_rec in rows:
                    if min_rec:
                        dt_wib = min_rec.replace(tzinfo=timezone.utc).astimezone(WIB) if min_rec.tzinfo is None else min_rec.astimezone(WIB)
                        new_map[str(d_uuid)] = dt_wib
                        if d_name:
                            new_map[d_name] = dt_wib
            except Exception as e:
                logger.debug(f"Could not preload device first_seen timestamps: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass
            self._first_seen_cache = new_map
            self._first_seen_cache_ts = now_ts
        return self._first_seen_cache.get(str(device_id))

    def _get_device_period_first_seen_wib(
        self,
        device_id: str,
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
    ) -> Optional[datetime]:
        """Returns earliest recorded_at (WIB) in GatewayTelemetryHistory within [start_dt, end_dt] (5m cached)."""
        if not start_dt or not end_dt:
            return self._get_device_first_seen_wib(device_id)
        import time as _time
        now_ts = _time.time()
        s_utc = start_dt.astimezone(timezone.utc).replace(tzinfo=None) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
        e_utc = end_dt.astimezone(timezone.utc).replace(tzinfo=None) if end_dt.tzinfo else (end_dt - timedelta(hours=7))
        period_key = f"{s_utc.strftime('%Y-%m-%d')}|{e_utc.strftime('%Y-%m-%d')}"
        if not hasattr(self, "_period_first_seen_cache"):
            self._period_first_seen_cache: Dict[str, Tuple[float, Dict[str, datetime]]] = {}
        cached_entry = self._period_first_seen_cache.get(period_key)
        if not cached_entry or (now_ts - cached_entry[0]) >= 300.0:
            new_map: Dict[str, datetime] = {}
            db = None
            try:
                from sqlalchemy import func
                from app.models.gateway_models import Device
                db = SessionLocal()
                rows = (
                    db.query(Device.id, Device.name, func.min(GatewayTelemetryHistory.recorded_at))
                    .join(GatewayTelemetryHistory, GatewayTelemetryHistory.device_id == Device.id)
                    .filter(
                        GatewayTelemetryHistory.deleted_at.is_(None),
                        GatewayTelemetryHistory.recorded_at >= s_utc,
                        GatewayTelemetryHistory.recorded_at <= e_utc,
                    )
                    .group_by(Device.id, Device.name)
                    .all()
                )
                for d_uuid, d_name, min_rec in rows:
                    if min_rec:
                        dt_wib = min_rec.replace(tzinfo=timezone.utc).astimezone(WIB) if min_rec.tzinfo is None else min_rec.astimezone(WIB)
                        new_map[str(d_uuid)] = dt_wib
                        if d_name:
                            new_map[d_name] = dt_wib
            except Exception as e:
                logger.debug(f"Could not preload period first_seen timestamps: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass
            self._period_first_seen_cache[period_key] = (now_ts, new_map)
            cached_entry = (now_ts, new_map)
        return cached_entry[1].get(str(device_id)) or self._get_device_first_seen_wib(device_id)

    @staticmethod
    def _resolve_last_seen_wib(
        live_payload: Optional[Dict[str, Any]] = None,
        rows: Optional[List[GatewayTelemetryHistory]] = None,
    ) -> Optional[datetime]:
        """Returns the latest real telemetry datetime (WIB-aware) observed from the gateway."""
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        candidates: List[datetime] = []

        if rows:
            for r in rows:
                if r and r.recorded_at:
                    r_dt = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                    candidates.append(r_dt)

        if live_payload and isinstance(live_payload, dict):
            rec_str = live_payload.get("recorded_at") or live_payload.get("datetime_utc7")
            if rec_str:
                clean_rec = str(rec_str).split(" (")[0].strip()
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                    try:
                        candidates.append(datetime.strptime(clean_rec[:19], fmt).replace(tzinfo=WIB))
                        break
                    except Exception:
                        pass
            ts = live_payload.get("timestamp")
            if ts and isinstance(ts, (int, float)) and ts > 1000000000:
                ts_sec = float(ts) / 1000.0 if ts > 100000000000 else float(ts)
                candidates.append(datetime.fromtimestamp(ts_sec, timezone.utc).astimezone(WIB))

            logs = live_payload.get("recent_system_logs")
            if logs:
                if isinstance(logs, str):
                    logs = logs.strip().split("\n")
                for line in logs:
                    m = re.search(r'\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\]', str(line))
                    if m:
                        try:
                            candidates.append(datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB))
                        except Exception:
                            pass

        if not candidates:
            return None
        latest = max(candidates)
        return min(latest, now_wib)

    @staticmethod
    def _merge_intervals(raw_intervals: List[Tuple[datetime, datetime]]) -> List[Tuple[datetime, datetime]]:
        if not raw_intervals:
            return []
        sorted_int = sorted(raw_intervals, key=lambda x: x[0])
        merged = [sorted_int[0]]
        for cur_s, cur_e in sorted_int[1:]:
            last_s, last_e = merged[-1]
            if cur_s <= last_e:
                merged[-1] = (last_s, max(last_e, cur_e))
            else:
                merged.append((cur_s, cur_e))
        return merged

    def _get_recording_outage_spans(
        self,
        device_id: Optional[str],
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        live_payload: Optional[Dict[str, Any]] = None,
        now_wib: Optional[datetime] = None,
    ) -> Tuple[List[Tuple[datetime, datetime, bool]], Optional[datetime]]:
        """
        Single Source of Truth for historical + ongoing CCTV recording outages from
        GatewayTelemetryHistory.nvr_recording == False (bulk-cached 60s across all devices).
        Returns:
            (spans: List[(start_wib, end_wib, is_active)], active_span_start_wib: Optional[datetime])
        Never bridges gaps > 15m (respects exclude_device_offline) and skips NVR OFFLINE / NOT_INSTALLED rows.
        """
        if not device_id:
            return [], None

        import time as _time
        now_wib = now_wib or datetime.now(timezone.utc).astimezone(WIB)
        now_ts = _time.time()

        if start_dt and end_dt:
            s_utc = start_dt.astimezone(timezone.utc).replace(tzinfo=None) if start_dt.tzinfo else (start_dt - timedelta(hours=7))
            e_utc = end_dt.astimezone(timezone.utc).replace(tzinfo=None) if end_dt.tzinfo else (end_dt - timedelta(hours=7))
        else:
            s_wib = now_wib.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            s_utc = s_wib.astimezone(timezone.utc).replace(tzinfo=None)
            e_utc = now_wib.astimezone(timezone.utc).replace(tzinfo=None)

        period_key = f"{s_utc.strftime('%Y-%m-%d')}|{e_utc.strftime('%Y-%m-%d')}"
        if not hasattr(self, "_rec_outage_spans_cache"):
            self._rec_outage_spans_cache: Dict[str, Tuple[float, Dict[str, List[Tuple[datetime, datetime]]]]] = {}

        cached_entry = self._rec_outage_spans_cache.get(period_key)
        if not cached_entry or (now_ts - cached_entry[0]) >= 180.0:
            raw_by_dev: Dict[str, List[datetime]] = {}
            db = None
            try:
                from sqlalchemy import text as _sa_text
                from app.models.gateway_models import Device
                db = SessionLocal()
                q_rows = (
                    db.query(
                        Device.id,
                        Device.name,
                        GatewayTelemetryHistory.recorded_at,
                        GatewayTelemetryHistory.nvr_status,
                    )
                    .join(Device, Device.id == GatewayTelemetryHistory.device_id)
                    .filter(
                        GatewayTelemetryHistory.deleted_at.is_(None),
                        GatewayTelemetryHistory.recorded_at >= s_utc,
                        GatewayTelemetryHistory.recorded_at <= e_utc,
                        GatewayTelemetryHistory.nvr_recording.is_(False),
                        _sa_text(
                            "NOT (EXTRACT(HOUR FROM (gateway_telemetry_history.recorded_at + INTERVAL '7 hours')) < 7 "
                            "AND CAST(gateway_telemetry_history.raw_payload AS TEXT) LIKE '%\"latest_record_time\": \"% 00:00:00 %')"
                        ),
                    )
                    .order_by(Device.name, GatewayTelemetryHistory.recorded_at.asc())
                    .all()
                )
                skip_statuses = {"OFFLINE", "DISCONNECTED", "NOT_INSTALLED", "N/A", "DISABLED", "NONE", ""}
                for d_uuid, d_name, rec_at, nvr_st in q_rows:
                    if not rec_at:
                        continue
                    st_up = str(nvr_st or "").strip().upper()
                    if st_up in skip_statuses:
                        continue
                    dt_wib = rec_at.replace(tzinfo=timezone.utc).astimezone(WIB) if rec_at.tzinfo is None else rec_at.astimezone(WIB)
                    key_name = str(d_name or d_uuid)
                    raw_by_dev.setdefault(key_name, []).append(dt_wib)
                    if d_name and str(d_uuid) != key_name:
                        raw_by_dev.setdefault(str(d_uuid), []).append(dt_wib)
            except Exception as e:
                logger.debug(f"Could not preload recording outage spans: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass

            stitched_map: Dict[str, List[Tuple[datetime, datetime]]] = {}
            for k_dev, ts_list in raw_by_dev.items():
                if not ts_list:
                    continue
                ts_list.sort()
                dev_spans: List[List[datetime]] = []
                for dt_w in ts_list:
                    if not dev_spans or (dt_w - dev_spans[-1][1]).total_seconds() > 900.0:
                        dev_spans.append([dt_w, dt_w])
                    else:
                        dev_spans[-1][1] = dt_w
                stitched_map[k_dev] = [
                    (sp[0], sp[1] if sp[1] > sp[0] else (sp[0] + timedelta(minutes=1)))
                    for sp in dev_spans
                ]

            self._rec_outage_spans_cache[period_key] = (now_ts, stitched_map)
            cached_entry = self._rec_outage_spans_cache[period_key]

        base_spans = cached_entry[1].get(str(device_id), [])
        if not base_spans:
            return [], None

        is_currently_not_rec = False
        if live_payload and isinstance(live_payload, dict):
            _m, _n, dvr_ok, rec_ok = self.evaluate_record_status(live_payload)
            if dvr_ok and not rec_ok:
                is_currently_not_rec = True

        result_spans: List[Tuple[datetime, datetime, bool]] = []
        active_start: Optional[datetime] = None
        last_idx = len(base_spans) - 1
        for idx, (sp_s, sp_e) in enumerate(base_spans):
            if idx == last_idx and is_currently_not_rec and (now_wib - sp_e).total_seconds() <= 900.0:
                eff_e = max(sp_e, now_wib)
                result_spans.append((sp_s, eff_e, True))
                active_start = sp_s
            else:
                result_spans.append((sp_s, sp_e, False))

        return result_spans, active_start

    def _get_telemetry_offline_gaps(
        self,
        device_id: Optional[str],
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        device_first_dt: Optional[datetime] = None,
        now_wib: Optional[datetime] = None,
    ) -> List[Tuple[datetime, datetime]]:
        """
        Single Source of Truth for actual telemetry silence gaps (> GAP_THRESHOLD_SECONDS / 15m)
        directly from GatewayTelemetryHistory.recorded_at (bulk-cached 60s across all devices).
        Enforces strict "No Data != Up": any interval > 15m without received telemetry is treated
        as an offline gap even if gateway_incident_alerts missed recording an alert.
        """
        if not device_id:
            return []

        import time as _time
        now_wib = now_wib or datetime.now(timezone.utc).astimezone(WIB)
        now_ts = _time.time()

        if start_dt and end_dt:
            s_wib = start_dt.astimezone(WIB) if start_dt.tzinfo else start_dt.replace(tzinfo=WIB)
            e_wib = end_dt.astimezone(WIB) if end_dt.tzinfo else end_dt.replace(tzinfo=WIB)
        else:
            s_wib = now_wib.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            e_wib = now_wib

        eff_e_wib = min(e_wib, now_wib)
        s_utc = s_wib.astimezone(timezone.utc).replace(tzinfo=None)
        e_utc = eff_e_wib.astimezone(timezone.utc).replace(tzinfo=None)

        period_key = f"{s_utc.strftime('%Y-%m-%d')}|{e_utc.strftime('%Y-%m-%d')}"
        if not hasattr(self, "_telemetry_gaps_cache"):
            self._telemetry_gaps_cache: Dict[
                str,
                Tuple[
                    float,
                    Dict[str, List[Tuple[datetime, datetime]]],
                    Dict[str, Tuple[datetime, datetime]],
                ],
            ] = {}

        cached_entry = self._telemetry_gaps_cache.get(period_key)
        if not cached_entry or (now_ts - cached_entry[0]) >= 180.0:
            gaps_map: Dict[str, List[Tuple[datetime, datetime]]] = {}
            bounds_map: Dict[str, Tuple[datetime, datetime]] = {}
            db = None
            try:
                from sqlalchemy import text as _sa_text
                db = SessionLocal()

                # 1. All inter-row telemetry gaps > GAP_THRESHOLD_SECONDS across all devices in period
                gap_sql = _sa_text("""
                    WITH ordered AS (
                        SELECT
                            t.device_id,
                            d.name AS device_name,
                            t.recorded_at,
                            LAG(t.recorded_at) OVER (PARTITION BY t.device_id ORDER BY t.recorded_at) AS prev_at
                        FROM gateway_telemetry_history t
                        JOIN devices d ON d.id = t.device_id
                        WHERE t.deleted_at IS NULL
                          AND t.recorded_at >= :s_utc
                          AND t.recorded_at <= :e_utc
                    )
                    SELECT device_id, device_name, prev_at, recorded_at
                    FROM ordered
                    WHERE prev_at IS NOT NULL
                      AND EXTRACT(EPOCH FROM (recorded_at - prev_at)) > :gap_sec
                    ORDER BY device_id, prev_at
                """)
                gap_rows = db.execute(
                    gap_sql,
                    {"s_utc": s_utc, "e_utc": e_utc, "gap_sec": float(GAP_THRESHOLD_SECONDS)},
                ).fetchall()

                for d_uuid, d_name, prev_at, rec_at in gap_rows:
                    if not prev_at or not rec_at:
                        continue
                    gs = prev_at.replace(tzinfo=timezone.utc).astimezone(WIB) if prev_at.tzinfo is None else prev_at.astimezone(WIB)
                    ge = rec_at.replace(tzinfo=timezone.utc).astimezone(WIB) if rec_at.tzinfo is None else rec_at.astimezone(WIB)
                    if ge <= gs:
                        continue
                    key_name = str(d_name or d_uuid)
                    gaps_map.setdefault(key_name, []).append((gs, ge))
                    if d_name and str(d_uuid) != key_name:
                        gaps_map.setdefault(str(d_uuid), []).append((gs, ge))

                # 2. Per-device first & last recorded_at in period (for leading/trailing gap detection)
                bounds_sql = _sa_text("""
                    SELECT
                        t.device_id,
                        d.name AS device_name,
                        MIN(t.recorded_at) AS min_at,
                        MAX(t.recorded_at) AS max_at
                    FROM gateway_telemetry_history t
                    JOIN devices d ON d.id = t.device_id
                    WHERE t.deleted_at IS NULL
                      AND t.recorded_at >= :s_utc
                      AND t.recorded_at <= :e_utc
                    GROUP BY t.device_id, d.name
                """)
                bound_rows = db.execute(bounds_sql, {"s_utc": s_utc, "e_utc": e_utc}).fetchall()
                for d_uuid, d_name, min_at, max_at in bound_rows:
                    if not min_at or not max_at:
                        continue
                    mn = min_at.replace(tzinfo=timezone.utc).astimezone(WIB) if min_at.tzinfo is None else min_at.astimezone(WIB)
                    mx = max_at.replace(tzinfo=timezone.utc).astimezone(WIB) if max_at.tzinfo is None else max_at.astimezone(WIB)
                    key_name = str(d_name or d_uuid)
                    bounds_map[key_name] = (mn, mx)
                    if d_name and str(d_uuid) != key_name:
                        bounds_map[str(d_uuid)] = (mn, mx)
            except Exception as e:
                logger.debug(f"Could not preload telemetry offline gaps: {e}")
            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass

            self._telemetry_gaps_cache[period_key] = (now_ts, gaps_map, bounds_map)
            cached_entry = self._telemetry_gaps_cache[period_key]

        dev_key = str(device_id)
        result: List[Tuple[datetime, datetime]] = list(cached_entry[1].get(dev_key, []))
        bounds = cached_entry[2].get(dev_key)

        if bounds:
            min_rec_wib, max_rec_wib = bounds
            # Leading gap: device already existed before period start, but first telemetry in period arrived > 15m late
            if device_first_dt and device_first_dt < s_wib and (min_rec_wib - s_wib).total_seconds() > GAP_THRESHOLD_SECONDS:
                result.append((s_wib, min_rec_wib))
            # Trailing gap: last telemetry in period stopped > 15m before period end / now
            if eff_e_wib > max_rec_wib and (eff_e_wib - max_rec_wib).total_seconds() > GAP_THRESHOLD_SECONDS:
                result.append((max_rec_wib, eff_e_wib))
        else:
            # Zero telemetry rows in this entire period: if device already existed, whole window is offline
            eff_s_wib = max(s_wib, device_first_dt) if device_first_dt else s_wib
            if eff_e_wib > eff_s_wib and (eff_e_wib - eff_s_wib).total_seconds() > GAP_THRESHOLD_SECONDS:
                result.append((eff_s_wib, eff_e_wib))

        return result

    def calculate_daily_breakdown(
        self,
        start_dt: Optional[datetime],
        end_dt: Optional[datetime],
        alerts: List[GatewayIncidentAlert],
        rows: Optional[List[GatewayTelemetryHistory]] = None,
        target_sla_pct: float = 98.0,
        live_payload: Optional[Dict[str, Any]] = None,
        kernel_uptime_sec: int = 0,
        first_seen_dt: Optional[datetime] = None,
        exclude_device_offline: bool = False,
        device_id: Optional[str] = None,
        device_offline_alerts: Optional[List[Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """
        Menghasilkan rincian SLA harian (Day 1..Day N) dengan algoritma Daily Time-Slicing:
        - Hari kalender dihitung dari kemunculan data pertama / waktu boot perangkat (bukan tanggal 1 jika perangkat belum ada).
        - Hari berjalan (hari ini) dihitung kuota berjalannya (misal 72.8m), bukan 1.440 menit.
        - Kuota observasi per hari: day_obs_sec = d_end - d_start.
        - Persamaan mutlak: Uptime + Downtime = Observasi.
        """
        now_wib = datetime.now(timezone.utc).astimezone(WIB)
        if start_dt and end_dt:
            s_date = start_dt.astimezone(WIB).date() if start_dt.tzinfo else start_dt.date()
            e_date = end_dt.astimezone(WIB).date() if end_dt.tzinfo else end_dt.date()
        else:
            ref_dt = now_wib
            if rows and rows[-1].recorded_at:
                r_dt = rows[-1].recorded_at
                ref_dt = r_dt.replace(tzinfo=timezone.utc).astimezone(WIB) if r_dt.tzinfo is None else r_dt.astimezone(WIB)
            s_date = datetime(ref_dt.year, ref_dt.month, 1).date()
            if ref_dt.year == now_wib.year and ref_dt.month == now_wib.month:
                e_date = now_wib.date()
            else:
                _, last_day = calendar.monthrange(ref_dt.year, ref_dt.month)
                e_date = datetime(ref_dt.year, ref_dt.month, last_day).date()

        # 1. Collect all candidate timestamps to determine the device's true first active & last-seen datetime
        last_seen_dt = self._resolve_last_seen_wib(live_payload=live_payload, rows=rows)
        candidate_dts: List[datetime] = []
        if first_seen_dt:
            candidate_dts.append(first_seen_dt)
        elif not rows and not alerts and kernel_uptime_sec and kernel_uptime_sec > 0:
            boot_ref = last_seen_dt if last_seen_dt else now_wib
            candidate_dts.append(boot_ref - timedelta(seconds=kernel_uptime_sec))

        if rows:
            for r in rows:
                if r.recorded_at:
                    r_dt = r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if r.recorded_at.tzinfo is None else r.recorded_at.astimezone(WIB)
                    candidate_dts.append(r_dt)

        if alerts:
            for a in alerts:
                if a.start_time:
                    a_dt = a.start_time.replace(tzinfo=timezone.utc).astimezone(WIB) if a.start_time.tzinfo is None else a.start_time.astimezone(WIB)
                    candidate_dts.append(a_dt)

        if live_payload:
            rec_str = live_payload.get("recorded_at") or live_payload.get("datetime_utc7")
            if rec_str:
                try:
                    clean_rec = str(rec_str).split(" (")[0].strip()
                    candidate_dts.append(datetime.strptime(clean_rec[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB))
                except Exception:
                    pass

        # 2. Pre-parse all unique minute system logs across rows AND live_payload for exact outage accounting
        unique_day_logs: Dict[str, Dict[str, Any]] = {}
        all_log_sources: List[Any] = []
        if rows:
            for r in rows:
                logs = r.raw_payload.get("recent_system_logs") if (r and r.raw_payload) else None
                if logs:
                    all_log_sources.append(logs)
        if live_payload and live_payload.get("recent_system_logs"):
            all_log_sources.append(live_payload.get("recent_system_logs"))

        selected_cam_set = None
        if live_payload and isinstance(live_payload.get("property"), dict):
            dev_p = live_payload.get("property") or {}
            sc = dev_p.get("selected_cameras")
            if sc and isinstance(sc, list) and len(sc) > 0:
                selected_cam_set = {str(x) for x in sc}
            elif isinstance(dev_p.get("total_cameras"), int) and dev_p["total_cameras"] > 0:
                selected_cam_set = {str(i + 1) for i in range(dev_p["total_cameras"])}

        for logs in all_log_sources:
            if isinstance(logs, str):
                logs = logs.strip().split("\n")
            for line in logs:
                parsed = self.parse_system_log_line(str(line), selected_cameras=selected_cam_set)
                ts_str, c_down, n_down, d_down, rec = parsed[:5]
                rec_loss = parsed[5] if len(parsed) > 5 else (0.0 if rec else 1.0)
                cam_statuses = parsed[6] if len(parsed) > 6 else {}

                if ts_str:
                    try:
                        candidate_dts.append(datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=WIB))
                    except Exception:
                        pass

                if ts_str and (c_down is not None or n_down is not None or d_down is not None or rec is not None):
                    d_key = ts_str[:10]  # YYYY-MM-DD
                    min_k = ts_str[:16]  # YYYY-MM-DD HH:MM
                    if d_key not in unique_day_logs:
                        unique_day_logs[d_key] = {}
                    if min_k not in unique_day_logs[d_key]:
                        unique_day_logs[d_key][min_k] = [
                            bool(c_down),
                            bool(n_down),
                            bool(d_down),
                            float(rec_loss),
                            cam_statuses,
                        ]
                    else:
                        if c_down is not None and c_down:
                            unique_day_logs[d_key][min_k][0] = True
                        if n_down is not None and n_down:
                            unique_day_logs[d_key][min_k][1] = True
                        if d_down is not None and d_down:
                            unique_day_logs[d_key][min_k][2] = True
                        if rec_loss > unique_day_logs[d_key][min_k][3]:
                            unique_day_logs[d_key][min_k][3] = float(rec_loss)
                            if cam_statuses:
                                unique_day_logs[d_key][min_k][4] = cam_statuses

        # 3. Determine device's first active datetime: never calculate fake observation days before device existed
        device_first_dt: Optional[datetime] = min(candidate_dts) if candidate_dts else None
        if device_first_dt:
            s_date = max(s_date, device_first_dt.date())
        if s_date > e_date:
            s_date = e_date

        daily_records: List[Dict[str, Any]] = []
        cur_date = s_date
        total_cpu_down_sec = 0.0
        total_cell_down_sec = 0.0
        total_dvr_down_sec = 0.0
        total_rec_down_sec = 0.0
        total_obs_sec = 0.0

        # Pre-process alerts (both RESOLVED and open ACTIVE) + live stale offline gap (> 10 minutes)
        cpu_raw: List[Tuple[datetime, datetime]] = []
        cell_raw: List[Tuple[datetime, datetime]] = []
        dvr_raw: List[Tuple[datetime, datetime]] = []
        rec_raw: List[Tuple[datetime, datetime]] = []
        if alerts:
            for a in alerts:
                if a.start_time:
                    s = a.start_time.astimezone(WIB) if a.start_time.tzinfo else a.start_time.replace(tzinfo=timezone.utc).astimezone(WIB)
                    e = (a.end_time.astimezone(WIB) if a.end_time.tzinfo else a.end_time.replace(tzinfo=timezone.utc).astimezone(WIB)) if a.end_time else now_wib
                    if e > s:
                        if a.metric == "cpu_modem":
                            # System Health (exclude_device_offline=False) tracks pure SmartBox Device availability
                            # (generic Device Offline alerts + telemetry silence > 15m), separate from USB modem
                            # hardware disconnects ([MODEM-CPU: TERPUTUS]) which belong to Cellular/Modem reporting.
                            if exclude_device_offline or self._is_generic_offline_alert(getattr(a, "description", "")):
                                cpu_raw.append((s, e))
                            cell_raw.append((s, e))  # Modem hardware loss directly cascades to cellular network downtime!
                        elif a.metric == "cellular":
                            cell_raw.append((s, e))
                        elif a.metric == "cpu_dvr":
                            dvr_raw.append((s, e))
                            rec_raw.append((s, e))  # CPU-DVR disconnection directly cascades to CCTV recording downtime
                        elif a.metric == "recording":
                            rec_raw.append((s, e))

        # Include historical + ongoing stitched recording outage spans from GatewayTelemetryHistory
        # AND active recording stalls from live_payload (NVR active_alerts / latest_record_time)
        # so Main Table, Detail Card, Daily Breakdown, Incident History, Excel, PDF, and /dvr share 100% identical numbers.
        rec_hist_spans, active_rec_hist_start = self._get_recording_outage_spans(
            device_id=device_id,
            start_dt=start_dt,
            end_dt=end_dt,
            live_payload=live_payload,
            now_wib=now_wib,
        )
        for sp_s, sp_e, _is_act in rec_hist_spans:
            if sp_e > sp_s:
                rec_raw.append((sp_s, sp_e))

        if live_payload:
            for st in self._extract_active_recording_stalls(
                live_payload=live_payload,
                now_wib=now_wib,
                fallback_start_dt=active_rec_hist_start,
            ):
                st_dt = st.get("start_dt")
                if st_dt and now_wib > st_dt:
                    rec_raw.append((st_dt, now_wib))

        # Authoritative timestamp-verified offline gaps (> 15m without any telemetry row in DB).
        # Enforces strict "No Data != Up": never count silent/unplugged periods as Uptime even if
        # gateway_incident_alerts missed recording an offline alert.
        telemetry_gaps = self._get_telemetry_offline_gaps(
            device_id=device_id,
            start_dt=start_dt,
            end_dt=end_dt,
            device_first_dt=device_first_dt,
            now_wib=now_wib,
        )

        # Observed Availability (ITIL/SRE standard): when exclude_device_offline=True,
        # collect SmartBox offline intervals (generic offline alerts + telemetry silence gaps > 15m + ongoing silent gap)
        # so unobserved offline time is excluded from BOTH Record (Uptime) and Observation Total
        # (never falsely counted as Recording Uptime, and never double-penalizing DVR for gateway outages).
        unobserved_raw: List[Tuple[datetime, datetime]] = []
        if exclude_device_offline:
            if device_offline_alerts:
                for a in device_offline_alerts:
                    if getattr(a, "start_time", None):
                        s = a.start_time.astimezone(WIB) if a.start_time.tzinfo else a.start_time.replace(tzinfo=timezone.utc).astimezone(WIB)
                        e = (a.end_time.astimezone(WIB) if a.end_time.tzinfo else a.end_time.replace(tzinfo=timezone.utc).astimezone(WIB)) if a.end_time else now_wib
                        if e > s:
                            unobserved_raw.append((s, e))
            for gs, ge in telemetry_gaps:
                if ge > gs:
                    unobserved_raw.append((gs, ge))
            if last_seen_dt and (now_wib - last_seen_dt).total_seconds() > GAP_THRESHOLD_SECONDS:
                unobserved_raw.append((last_seen_dt, now_wib))
        unobserved_merged = self._merge_intervals(unobserved_raw) if unobserved_raw else []

        # When exclude_device_offline=False (System Health / SLA Device column):
        # merge every telemetry silence gap > 15m directly into Downtime across all subsystems.
        if not exclude_device_offline and telemetry_gaps:
            for gs, ge in telemetry_gaps:
                if ge > gs:
                    gap_span = (gs, ge)
                    cpu_raw.append(gap_span)
                    cell_raw.append(gap_span)
                    dvr_raw.append(gap_span)
                    rec_raw.append(gap_span)

        # Provisional offline: if gateway stopped sending telemetry > 15 minutes, stop Uptime at last_seen_dt
        # and count [last_seen_dt, now_wib] as ongoing downtime across all subsystems until telemetry recovers.
        if not exclude_device_offline and last_seen_dt and (now_wib - last_seen_dt).total_seconds() > GAP_THRESHOLD_SECONDS:
            offline_span = (last_seen_dt, now_wib)
            cpu_raw.append(offline_span)
            cell_raw.append(offline_span)
            dvr_raw.append(offline_span)
            rec_raw.append(offline_span)

        cpu_merged = self._merge_intervals(cpu_raw)
        cell_merged = self._merge_intervals(cell_raw)
        dvr_merged = self._merge_intervals(dvr_raw)
        rec_merged = self._merge_intervals(rec_raw)

        while cur_date <= e_date:
            d_start = datetime(cur_date.year, cur_date.month, cur_date.day, 0, 0, 0, tzinfo=WIB)
            d_end = datetime(cur_date.year, cur_date.month, cur_date.day, 23, 59, 59, tzinfo=WIB)
            d_str = cur_date.strftime("%Y-%m-%d")

            # On first active day: observation starts at first active boot/registration time
            if device_first_dt and cur_date == device_first_dt.date():
                d_start = max(d_start, device_first_dt)

            # On current ongoing day (today): observation ends at current time
            if cur_date == now_wib.date():
                d_end = min(d_end, now_wib)

            day_obs_sec = min(86400.0, max(60.0, (d_end - d_start).total_seconds()))
            if exclude_device_offline and unobserved_merged:
                day_unobs_sec = 0.0
                for us, ue in unobserved_merged:
                    ov_s = max(us, d_start)
                    ov_e = min(ue, d_end)
                    if ov_e > ov_s:
                        day_unobs_sec += (ov_e - ov_s).total_seconds()
                day_obs_sec = max(0.0, day_obs_sec - day_unobs_sec)
            day_quota_min = round(day_obs_sec / 60.0, 1)

            day_cpu_down_sec = 0.0
            day_cell_down_sec = 0.0
            day_dvr_down_sec = 0.0
            day_rec_down_sec = 0.0
            rec_channels_info = "4 / 4 Cams"

            if cur_date > now_wib.date():
                pass
            elif cpu_merged or cell_merged or dvr_merged or rec_merged or (d_str in unique_day_logs and unique_day_logs[d_str]):
                # 1. Primary authoritative source: Merged Incident Alerts + Provisional Offline Gap
                alert_cpu_sec = 0.0
                alert_cell_sec = 0.0
                alert_dvr_sec = 0.0
                alert_rec_sec = 0.0

                if cpu_merged or cell_merged or dvr_merged or rec_merged:
                    for s, e in cpu_merged:
                        overlap_s = max(s, d_start)
                        overlap_e = min(e, d_end)
                        if overlap_e > overlap_s:
                            alert_cpu_sec += (overlap_e - overlap_s).total_seconds()
                    for s, e in cell_merged:
                        overlap_s = max(s, d_start)
                        overlap_e = min(e, d_end)
                        if overlap_e > overlap_s:
                            alert_cell_sec += (overlap_e - overlap_s).total_seconds()
                    for s, e in dvr_merged:
                        overlap_s = max(s, d_start)
                        overlap_e = min(e, d_end)
                        if overlap_e > overlap_s:
                            alert_dvr_sec += (overlap_e - overlap_s).total_seconds()
                    if rec_merged:
                        for s, e in rec_merged:
                            overlap_s = max(s, d_start)
                            overlap_e = min(e, d_end)
                            if overlap_e > overlap_s:
                                alert_rec_sec += (overlap_e - overlap_s).total_seconds()
                    else:
                        alert_rec_sec = alert_dvr_sec

                # 2. Additional real-time minute logs from daemon buffer not yet closed as an alert
                extra_cpu_sec = 0.0
                extra_cell_sec = 0.0
                extra_dvr_sec = 0.0
                extra_rec_sec = 0.0

                if d_str in unique_day_logs and unique_day_logs[d_str]:
                    day_mins = unique_day_logs[d_str]
                    for min_k, v in day_mins.items():
                        try:
                            m_dt = datetime.strptime(min_k, "%Y-%m-%d %H:%M").replace(tzinfo=WIB)
                            m_end = m_dt + timedelta(minutes=1)
                            if exclude_device_offline and v[0] and not any(max(s, m_dt) < min(e, m_end) for s, e in cpu_merged):
                                extra_cpu_sec += 60.0
                            if v[1] and not any(max(s, m_dt) < min(e, m_end) for s, e in cell_merged):
                                extra_cell_sec += 60.0
                            if v[2] and not any(max(s, m_dt) < min(e, m_end) for s, e in dvr_merged):
                                extra_dvr_sec += 60.0
                            # Recording downtime is authoritatively derived from rec_merged (stitched DB spans + active stalls + cpu_dvr);
                            # do not add unbacked 30m recent_system_logs buffer minutes that have no matching incident.
                        except Exception:
                            pass

                    day_cams = [v[4] for v in day_mins.values() if len(v) > 4 and v[4]]
                    if day_cams:
                        last_cams = day_cams[-1]
                        tot_c = len(last_cams)
                        rec_c = sum(1 for st in last_cams.values() if "RECORD" in str(st).upper() and "NOT" not in str(st).upper())
                        rec_channels_info = f"{rec_c} / {tot_c} Cams"

                day_cpu_down_sec = alert_cpu_sec + extra_cpu_sec
                day_cell_down_sec = alert_cell_sec + extra_cell_sec
                day_dvr_down_sec = alert_dvr_sec + extra_dvr_sec
                day_rec_down_sec = alert_rec_sec + extra_rec_sec

                if day_rec_down_sec >= day_obs_sec and rec_channels_info == "4 / 4 Cams":
                    rec_channels_info = "0 / 4 Cams"
            elif rows and len(rows) >= 2:
                for i in range(len(rows) - 1):
                    curr_r = rows[i]
                    next_r = rows[i + 1]
                    t1 = curr_r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if curr_r.recorded_at.tzinfo is None else curr_r.recorded_at.astimezone(WIB)
                    t2 = next_r.recorded_at.replace(tzinfo=timezone.utc).astimezone(WIB) if next_r.recorded_at.tzinfo is None else next_r.recorded_at.astimezone(WIB)
                    overlap_s = max(t1, d_start)
                    overlap_e = min(t2, d_end)
                    if overlap_e > overlap_s:
                        dur = min(float(GAP_THRESHOLD_SECONDS), (overlap_e - overlap_s).total_seconds())
                        m_up, n_up, d_up, is_rec = self.evaluate_record_status(
                            curr_r.raw_payload,
                            curr_r.sim_status,
                            curr_r.signal_csq,
                            curr_r.nvr_status,
                            curr_r.nvr_recording
                        )
                        if not m_up:
                            day_cpu_down_sec += dur
                        if not n_up:
                            day_cell_down_sec += dur
                        if not d_up:
                            day_dvr_down_sec += dur
                        if not is_rec:
                            day_rec_down_sec += dur
                for s, e in dvr_merged:
                    overlap_s = max(s, d_start)
                    overlap_e = min(e, d_end)
                    if overlap_e > overlap_s:
                        day_dvr_down_sec += (overlap_e - overlap_s).total_seconds()
                day_rec_down_sec = day_dvr_down_sec

            # Clamp downtimes strictly within actual day observation seconds
            day_cpu_down_sec = min(day_obs_sec, max(0.0, day_cpu_down_sec))
            day_cell_down_sec = min(day_obs_sec, max(0.0, day_cell_down_sec))
            day_dvr_down_sec = min(day_obs_sec, max(0.0, day_dvr_down_sec))
            day_rec_down_sec = min(day_obs_sec, max(0.0, day_rec_down_sec))

            cpu_down_min = round(day_cpu_down_sec / 60.0, 1)
            cpu_up_min = round(max(0.0, day_quota_min - cpu_down_min), 1)
            cpu_sr = round(max(0.0, min(100.0, (cpu_up_min / day_quota_min * 100.0))), 1) if day_quota_min > 0 else 0.0
            cpu_sla_diff = round(cpu_sr - target_sla_pct, 1)
            cpu_status = "Achieved" if cpu_sr >= target_sla_pct else "Not Achieved"

            cell_down_min = round(day_cell_down_sec / 60.0, 1)
            cell_up_min = round(max(0.0, day_quota_min - cell_down_min), 1)
            cell_sr = round(max(0.0, min(100.0, (cell_up_min / day_quota_min * 100.0))), 1) if day_quota_min > 0 else 0.0
            cell_sla_diff = round(cell_sr - target_sla_pct, 1)
            cell_status = "Achieved" if cell_sr >= target_sla_pct else "Not Achieved"

            dvr_down_min = round(day_dvr_down_sec / 60.0, 1)
            dvr_up_min = round(max(0.0, day_quota_min - dvr_down_min), 1)
            dvr_sr = round(max(0.0, min(100.0, (dvr_up_min / day_quota_min * 100.0))), 1) if day_quota_min > 0 else 0.0
            dvr_sla_diff = round(dvr_sr - target_sla_pct, 1)
            dvr_status = "Achieved" if dvr_sr >= target_sla_pct else "Not Achieved"

            rec_down_min = round(day_rec_down_sec / 60.0, 1)
            rec_up_min = round(max(0.0, day_quota_min - rec_down_min), 1)
            rec_sr = round(max(0.0, min(100.0, (rec_up_min / day_quota_min * 100.0))), 1) if day_quota_min > 0 else 0.0
            rec_sla_diff = round(rec_sr - target_sla_pct, 1)
            rec_status = "Achieved" if rec_sr >= target_sla_pct else "Not Achieved"

            daily_records.append({
                "day": cur_date.day,
                "date": cur_date.strftime("%d %b %Y"),
                "day_name": cur_date.strftime("%a"),
                "target_sla": target_sla_pct,
                "observation_min": day_quota_min,

                # Default / CPU - Modem table display
                "uptime_min": cpu_up_min,
                "downtime_min": cpu_down_min,
                "success_rate": cpu_sr,
                "sla_diff": cpu_sla_diff,
                "sla_status": cpu_status,

                "cpu_modem_uptime_min": cpu_up_min,
                "cpu_modem_downtime_min": cpu_down_min,
                "cpu_modem_success_rate": cpu_sr,
                "cpu_modem_sla_diff": cpu_sla_diff,
                "cpu_modem_status_sla": cpu_status,

                # Cellular / Network metrics
                "cellular_uptime_min": cell_up_min,
                "cellular_downtime_min": cell_down_min,
                "cellular_success_rate": cell_sr,
                "cellular_sla_diff": cell_sla_diff,
                "cellular_status_sla": cell_status,

                # CPU – DVR Communication metrics
                "cpu_dvr_uptime_min": dvr_up_min,
                "cpu_dvr_downtime_min": dvr_down_min,
                "cpu_dvr_success_rate": dvr_sr,
                "cpu_dvr_sla_diff": dvr_sla_diff,
                "cpu_dvr_status_sla": dvr_status,

                # Recording metrics
                "rec_uptime_min": rec_up_min,
                "rec_downtime_min": rec_down_min,
                "rec_success_rate": rec_sr,
                "rec_sla_diff": rec_sla_diff,
                "rec_status_sla": rec_status,
                "rec_channels": rec_channels_info,
                "rec_condition": "Full Recording" if rec_sr >= target_sla_pct else ("Partial Recording" if rec_sr > 0 else "Not Recording"),
            })

            total_cpu_down_sec += day_cpu_down_sec
            total_cell_down_sec += day_cell_down_sec
            total_dvr_down_sec += day_dvr_down_sec
            total_rec_down_sec += day_rec_down_sec
            total_obs_sec += day_obs_sec

            cur_date += timedelta(days=1)

        total_obs_min_exact = total_obs_sec / 60.0
        total_obs_min_rounded = round(total_obs_min_exact, 1)

        total_cpu_up_min = min(total_obs_min_rounded, round(max(0.0, (total_obs_sec - total_cpu_down_sec) / 60.0), 1))
        total_cpu_down_min = round(total_cpu_down_sec / 60.0, 1)
        avg_cpu_sr = round(min(100.0, max(0.0, ((total_obs_sec - total_cpu_down_sec) / total_obs_sec) * 100.0)), 1) if total_obs_sec > 0 else 0.0

        total_cell_up_min = min(total_obs_min_rounded, round(max(0.0, (total_obs_sec - total_cell_down_sec) / 60.0), 1))
        total_cell_down_min = round(total_cell_down_sec / 60.0, 1)
        avg_cell_sr = round(min(100.0, max(0.0, ((total_obs_sec - total_cell_down_sec) / total_obs_sec) * 100.0)), 1) if total_obs_sec > 0 else 0.0

        total_dvr_up_min = min(total_obs_min_rounded, round(max(0.0, (total_obs_sec - total_dvr_down_sec) / 60.0), 1))
        total_dvr_down_min = round(total_dvr_down_sec / 60.0, 1)
        avg_dvr_sr = round(min(100.0, max(0.0, ((total_obs_sec - total_dvr_down_sec) / total_obs_sec) * 100.0)), 1) if total_obs_sec > 0 else 0.0

        total_rec_up_min = min(total_obs_min_rounded, round(max(0.0, (total_obs_sec - total_rec_down_sec) / 60.0), 1))
        total_rec_down_min = round(total_rec_down_sec / 60.0, 1)
        avg_rec_sr = round(min(100.0, max(0.0, ((total_obs_sec - total_rec_down_sec) / total_obs_sec) * 100.0)), 1) if total_obs_sec > 0 else 0.0

        daily_summary = {
            "total_days": len(daily_records),
            "target_sla_pct": target_sla_pct,
            "total_obs_min": round(total_obs_sec / 60.0, 1),
            "total_cpu_modem_uptime_min": total_cpu_up_min,
            "total_cpu_modem_downtime_min": total_cpu_down_min,
            "avg_cpu_modem_success_rate": avg_cpu_sr,
            "cpu_modem_sla_status": "Achieved" if avg_cpu_sr >= target_sla_pct else "Not Achieved",
            "total_cellular_uptime_min": total_cell_up_min,
            "total_cellular_downtime_min": total_cell_down_min,
            "avg_cellular_success_rate": avg_cell_sr,
            "cellular_sla_status": "Achieved" if avg_cell_sr >= target_sla_pct else "Not Achieved",
            "total_cpu_dvr_uptime_min": total_dvr_up_min,
            "total_cpu_dvr_downtime_min": total_dvr_down_min,
            "avg_cpu_dvr_success_rate": avg_dvr_sr,
            "cpu_dvr_sla_status": "Achieved" if avg_dvr_sr >= target_sla_pct else "Not Achieved",
            "total_rec_uptime_min": total_rec_up_min,
            "total_rec_downtime_min": total_rec_down_min,
            "avg_rec_success_rate": avg_rec_sr,
            "rec_sla_status": "Achieved" if avg_rec_sr >= target_sla_pct else "Not Achieved",
        }

        return daily_records, daily_summary


sla_calculator_service = SLACalculatorService()
