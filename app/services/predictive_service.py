import os
import json
import time
import logging
import threading
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional

from sqlalchemy import text
from app.core.database import engine

logger = logging.getLogger("predictive-service")

WIB_TZ = timezone(timedelta(hours=7))

MODULE_META = {
    "system_health": {
        "key": "system_health",
        "title": "System Health & Power",
        "horizon": "72–96 jam",
        "warn_threshold": 65,
        "crit_threshold": 80,
        "model_file": "catboost_sys_health.cbm",
        "description": "Prediksi risiko kegagalan SBC/CPU, overheat, undervoltage, dan utilisasi memori/root storage dalam 72–96 jam ke depan.",
        "top_features": [
            {"name": "Drop Tegangan (Undervoltage)", "weight": "31%", "desc": "Tren kejadian tegangan listrik tidak stabil 48 jam terakhir"},
            {"name": "Kenaikan Suhu CPU", "weight": "26%", "desc": "Tren kenaikan suhu prosesor SBC 48 jam terakhir"},
            {"name": "Penggunaan RAM Meningkat", "weight": "18%", "desc": "Indikasi beban memori / daemon terus naik"},
            {"name": "Storage Root Penuh", "weight": "14%", "desc": "Akumulasi log pada partisi root SD Card/eMMC"},
            {"name": "Efisiensi Pendinginan CPU", "weight": "8%", "desc": "Rasio panas terhadap beban CPU"},
        ],
    },
    "cellular": {
        "key": "cellular",
        "title": "Cellular Connectivity",
        "horizon": "24–48 jam",
        "warn_threshold": 70,
        "crit_threshold": 85,
        "model_file": "catboost_cellular.cbm",
        "description": "Prediksi risiko putus koneksi seluler, degradasi sinyal CSQ/RSRP, packet loss, dan modem USB hang dalam 24–48 jam ke depan.",
        "top_features": [
            {"name": "Lonjakan Packet Loss", "weight": "28%", "desc": "Persentase paket data hilang 48 jam terakhir"},
            {"name": "Penurunan Sinyal (CSQ)", "weight": "22%", "desc": "Tren melemahnya kualitas sinyal seluler 24 jam"},
            {"name": "Modem USB Sering Reset", "weight": "20%", "desc": "Frekuensi koneksi USB modem terputus/reconnect"},
            {"name": "Periode Putus Total (100% Loss)", "weight": "14%", "desc": "Frekuensi internet mati total selama 48 jam"},
            {"name": "Latensi / Ping Melambat", "weight": "10%", "desc": "Kenaikan waktu respon jaringan ke server"},
        ],
    },
    "dvr": {
        "key": "dvr",
        "title": "DVR & Recording",
        "horizon": "72–96 jam",
        "warn_threshold": 65,
        "crit_threshold": 80,
        "model_file": "catboost_dvr.cbm",
        "description": "Prediksi risiko kegagalan NVR/CCTV, degradasi kesehatan SMART HDD, bad sector, dan kegagalan perekaman dalam 72–96 jam ke depan.",
        "top_features": [
            {"name": "Penambahan Bad Sector HDD", "weight": "35%", "desc": "Pertambahan sektor rusak SMART disk dalam 48 jam"},
            {"name": "Penurunan Kesehatan HDD", "weight": "24%", "desc": "Turunnya persentase kesehatan SMART HDD"},
            {"name": "Kenaikan Suhu HDD", "weight": "18%", "desc": "Tren panas berlebih di dalam casing NVR"},
            {"name": "Koneksi NVR Putus-Nyambung", "weight": "13%", "desc": "Rasio link komunikasi ke NVR/CCTV terputus"},
            {"name": "Rekaman Kamera Terhenti", "weight": "8%", "desc": "Durasi berhenti merekam pada channel CCTV"},
        ],
    },
}

MODULE_ALIASES = {
    "system_health": "system_health",
    "system-health": "system_health",
    "sys": "system_health",
    "cellular": "cellular",
    "cell": "cellular",
    "dvr": "dvr",
    "dvr-recording": "dvr",
    "dvr_recording": "dvr",
}


def _safe_parse_json(raw_txt: Optional[str]) -> Optional[Dict[str, Any]]:
    if not raw_txt:
        return None
    try:
        return json.loads(raw_txt.replace("\x00", ""))
    except Exception:
        return None


def _normalize_variant(hw_model: Optional[str], prop: Any = None) -> str:
    s = f"{hw_model or ''} {prop or ''}".lower()
    if "putih" in s or "white" in s or "rockchip" in s or "rk35" in s or "dsgw" in s:
        return "SmartBox White"
    if "hitam" in s or "black" in s or "raspberry" in s or "rpi" in s or "bcm" in s:
        return "SmartBox Black"
    return "SmartBox Black"


class PredictiveService:
    """
    Self-contained in-process CatBoost Predictive Maintenance service.
    Loads the 3 .cbm models directly inside agent-pqube/backend (app/ml_models/)
    and evaluates 72h PostgreSQL MQTT telemetry on a background loop — zero external
    port 8001 microservice required.
    """

    def __init__(self):
        self.refresh_interval_sec = int(os.getenv("ML_REFRESH_INTERVAL_SEC", "900"))  # 15 min
        self._cache_file = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "predictive_cache.json",
        )
        self._lock = threading.Lock()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._last_sync_wib: Optional[str] = None
        self._last_sync_ts: float = 0.0
        self._ml_online: bool = False
        self._ml_error: Optional[str] = None
        self._is_syncing: bool = False
        self._models_loaded: bool = False
        self._stop_event = threading.Event()
        self._bg_thread: Optional[threading.Thread] = None
        self._load_disk_cache()

    def _load_disk_cache(self):
        try:
            if os.path.exists(self._cache_file):
                with open(self._cache_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                if isinstance(saved, dict) and isinstance(saved.get("devices"), dict):
                    self._cache = saved["devices"]
                    self._last_sync_wib = saved.get("last_sync_wib")
                    self._ml_online = True
                    logger.info(f"PredictiveService: Hydrated {len(self._cache)} gateways instantly from disk cache")
        except Exception as e:
            logger.debug(f"PredictiveService disk cache load skipped: {e}")

    def _save_disk_cache(self, data: Dict[str, Dict[str, Any]], last_sync_wib: str):
        try:
            tmp = self._cache_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"last_sync_wib": last_sync_wib, "devices": data}, f)
            os.replace(tmp, self._cache_file)
        except Exception as e:
            logger.debug(f"PredictiveService disk cache save failed: {e}")

    def _ensure_models_loaded(self) -> bool:
        if self._models_loaded:
            return self._ml_online
        try:
            from app.services.ml_engine import load_models_at_startup, state
            if not state.models:
                load_models_at_startup()
            loaded_keys = list(state.models.keys())
            self._models_loaded = True
            self._ml_online = len(loaded_keys) == 3
            if not self._ml_online:
                self._ml_error = f"Hanya {len(loaded_keys)}/3 model CatBoost termuat ({loaded_keys}). Pastikan file .cbm ada di backend/app/ml_models/."
            else:
                self._ml_error = None
                logger.info(f"PredictiveService: In-process CatBoost models ready ({loaded_keys})")
            return self._ml_online
        except Exception as e:
            self._ml_online = False
            self._ml_error = f"Gagal memuat in-process CatBoost engine: {e}"
            logger.error(self._ml_error)
            return False

    def start_background_loop(self):
        if self._bg_thread and self._bg_thread.is_alive():
            return
        self._stop_event.clear()
        self._bg_thread = threading.Thread(target=self._run_loop, name="predictive-sync", daemon=True)
        self._bg_thread.start()
        logger.info(f"PredictiveService in-process sync started (interval={self.refresh_interval_sec}s)")

    def stop_background_loop(self):
        self._stop_event.set()

    def _run_loop(self):
        # Give FastAPI/MQTT 15s to settle before running background CatBoost refresh
        if self._stop_event.wait(15.0):
            return
        while not self._stop_event.is_set():
            try:
                self.sync_from_database()
            except Exception as e:
                logger.warning(f"PredictiveService background sync error: {e}")
            self._stop_event.wait(self.refresh_interval_sec)

    def sync_from_database(self, lookback_hours: int = 72) -> Dict[str, Any]:
        """Pulls 72h hourly-sampled raw telemetry from PostgreSQL and runs in-process CatBoost inference."""
        with self._lock:
            if self._is_syncing:
                return {"status": "already_syncing", "cached_devices": len(self._cache)}
            self._is_syncing = True

        t0 = time.time()
        try:
            if not self._ensure_models_loaded():
                return {
                    "status": "ml_offline",
                    "error": self._ml_error,
                    "cached_devices": len(self._cache),
                }

            from app.services.ml_engine import (
                state as ml_state,
                parse_sys_record,
                parse_cell_record,
                parse_dvr_record,
                preprocess_sys_records,
                preprocess_cell_records,
                preprocess_dvr_records,
                run_module_prediction,
                calculate_overall_severity,
                generate_recommendations,
            )

            # 1. Load active devices + client metadata
            devices_meta: Dict[str, Dict[str, Any]] = {}
            with engine.connect() as conn:
                dev_rows = conn.execute(text("""
                    SELECT d.id::text AS dev_uuid,
                           d.name AS gw_name,
                           d.location,
                           d.hardware_model,
                           d.property::text AS prop_txt,
                           d.vpn_ip,
                           d.host_reachable,
                           COALESCE(c.name, '-') AS client_name
                    FROM devices d
                    LEFT JOIN clients c ON c.id = d.client_id
                    WHERE d.is_active = TRUE AND d.deleted_at IS NULL
                """)).fetchall()

                for r in dev_rows:
                    dev_uuid, gw_name, loc, hw, prop_txt, vpn_ip, host_reach, client_name = r
                    devices_meta[dev_uuid] = {
                        "device_uuid": dev_uuid,
                        "gateway_id": gw_name or dev_uuid,
                        "location": loc or gw_name or dev_uuid,
                        "hardware_model": hw or "-",
                        "variant": _normalize_variant(hw, prop_txt),
                        "vpn_ip": vpn_ip,
                        "host_reachable": host_reach,
                        "client_name": client_name or "-",
                    }

                # 2. Pull 72h telemetry anchored to newest DB timestamp
                telem_rows = conn.execute(text(f"""
                    WITH anchor AS (
                        SELECT COALESCE(MAX(recorded_at), (NOW() AT TIME ZONE 'UTC')) AS max_ts
                        FROM gateway_telemetry_history
                    )
                    SELECT DISTINCT ON (t.device_id, date_trunc('hour', t.recorded_at))
                           t.device_id::text AS dev_uuid,
                           t.recorded_at,
                           t.raw_payload::text AS raw_txt
                    FROM gateway_telemetry_history t
                    JOIN devices d ON d.id = t.device_id
                    CROSS JOIN anchor a
                    WHERE d.is_active = TRUE
                      AND d.deleted_at IS NULL
                      AND t.recorded_at >= a.max_ts - interval '{int(lookback_hours)} hours'
                      AND t.raw_payload IS NOT NULL
                    ORDER BY t.device_id, date_trunc('hour', t.recorded_at), t.recorded_at DESC
                """)).fetchall()

            # Group records by device_uuid
            records_by_dev: Dict[str, List[Dict[str, Any]]] = {}
            latest_ts_by_dev: Dict[str, datetime] = {}
            for dev_uuid, rec_at, raw_txt in telem_rows:
                parsed = _safe_parse_json(raw_txt)
                if not parsed:
                    continue
                if rec_at:
                    parsed["recorded_at_utc"] = rec_at.strftime("%Y-%m-%dT%H:%M:%SZ")
                    prev_ts = latest_ts_by_dev.get(dev_uuid)
                    if prev_ts is None or rec_at > prev_ts:
                        latest_ts_by_dev[dev_uuid] = rec_at
                records_by_dev.setdefault(dev_uuid, []).append(parsed)

            # 3. Run in-process CatBoost inference per gateway (yielding GIL briefly so HTTP stays responsive)
            new_cache: Dict[str, Dict[str, Any]] = {}
            for idx, (dev_uuid, recs) in enumerate(records_by_dev.items()):
                if idx > 0 and idx % 5 == 0:
                    time.sleep(0.01)
                meta = devices_meta.get(dev_uuid)
                if not meta:
                    continue
                gw_id = meta["gateway_id"]
                site = meta["location"]
                variant = meta["variant"]

                try:
                    sys_parsed = [p for p in (parse_sys_record(r, gw_id, site, variant) for r in recs) if p]
                    cell_parsed = [p for p in (parse_cell_record(r, gw_id, site, variant) for r in recs) if p]
                    dvr_parsed = [p for p in (parse_dvr_record(r, gw_id, site, variant) for r in recs) if p]

                    preds: Dict[str, Dict[str, Any]] = {}
                    telem_summary: Dict[str, Dict[str, Any]] = {}

                    s_res = preprocess_sys_records(sys_parsed, ml_state.feature_names["system_health"]) if sys_parsed else None
                    if s_res:
                        s_feats, s_metrics = s_res
                        preds["system_health"] = run_module_prediction("system_health", s_feats)
                        telem_summary["system_health"] = s_metrics
                    else:
                        preds["system_health"] = {"probability": 0.1, "prob_pct": 10.0, "severity": "Normal", "horizon": "72–96 jam"}
                        telem_summary["system_health"] = {}

                    c_res = preprocess_cell_records(cell_parsed, ml_state.feature_names["cellular"]) if cell_parsed else None
                    if c_res:
                        c_feats, c_metrics = c_res
                        preds["cellular"] = run_module_prediction("cellular", c_feats)
                        telem_summary["cellular"] = c_metrics
                    else:
                        preds["cellular"] = {"probability": 0.1, "prob_pct": 10.0, "severity": "Normal", "horizon": "24–48 jam"}
                        telem_summary["cellular"] = {}

                    d_res = preprocess_dvr_records(dvr_parsed, ml_state.feature_names["dvr"]) if dvr_parsed else None
                    if d_res:
                        d_feats, d_metrics = d_res
                        preds["dvr"] = run_module_prediction("dvr", d_feats)
                        telem_summary["dvr"] = d_metrics
                    else:
                        preds["dvr"] = {"probability": 0.1, "prob_pct": 10.0, "severity": "Normal", "horizon": "72–96 jam"}
                        telem_summary["dvr"] = {}

                    overall_sev = calculate_overall_severity(
                        preds["system_health"]["severity"],
                        preds["cellular"]["severity"],
                        preds["dvr"]["severity"],
                    )

                    raw_recs = generate_recommendations(
                        gateway_id=gw_id,
                        sys_pred=preds["system_health"],
                        cell_pred=preds["cellular"],
                        dvr_pred=preds["dvr"],
                        sys_metrics=telem_summary["system_health"],
                        cell_metrics=telem_summary["cellular"],
                        dvr_metrics=telem_summary["dvr"],
                    )
                    norm_recs = [
                        {
                            "module": r.get("category") or r.get("module") or "General",
                            "severity": (r.get("priority") or r.get("severity") or "Normal").title(),
                            "action": r.get("action") or "",
                            "detail": r.get("detail") or "",
                        }
                        for r in raw_recs
                        if isinstance(r, dict)
                    ]

                    last_utc = latest_ts_by_dev.get(dev_uuid)
                    last_wib_str = (
                        last_utc.replace(tzinfo=timezone.utc).astimezone(WIB_TZ).strftime("%Y-%m-%d %H:%M WIB")
                        if last_utc
                        else "-"
                    )

                    new_cache[gw_id] = {
                        "gateway_id": gw_id,
                        "device_uuid": dev_uuid,
                        "location": site,
                        "client_name": meta["client_name"],
                        "variant": variant,
                        "vpn_ip": meta.get("vpn_ip"),
                        "host_reachable": meta.get("host_reachable"),
                        "overall_severity": overall_sev,
                        "predictions": preds,
                        "telemetry": telem_summary,
                        "recommendations": norm_recs,
                        "last_telemetry_wib": last_wib_str,
                        "records_analyzed": len(recs),
                        "data_source": "postgresql_72h_inprocess_catboost",
                    }
                except Exception as dev_err:
                    logger.debug(f"PredictiveService skipped {gw_id}: {dev_err}")

            now_wib = datetime.now(WIB_TZ).strftime("%d %b %Y, %H:%M:%S WIB")
            with self._lock:
                if new_cache:
                    self._cache = new_cache
                self._last_sync_wib = now_wib
                self._last_sync_ts = time.time()
                self._ml_error = None

            if new_cache:
                self._save_disk_cache(new_cache, now_wib)

            elapsed = round(time.time() - t0, 2)
            logger.info(f"PredictiveService (in-process) synced {len(new_cache)} gateways in {elapsed}s")
            return {
                "status": "success",
                "total_evaluated": len(new_cache),
                "elapsed_seconds": elapsed,
                "last_sync": now_wib,
            }
        except Exception as e:
            logger.error(f"PredictiveService sync_from_database failed: {e}")
            self._ml_error = str(e)
            return {"status": "error", "error": str(e), "cached_devices": len(self._cache)}
        finally:
            with self._lock:
                self._is_syncing = False

    def _ensure_hydrated(self):
        if not self._cache and not self._is_syncing:
            threading.Thread(target=self.sync_from_database, name="predictive-hydrate", daemon=True).start()

    def get_module_dashboard(
        self,
        module: str = "system_health",
        search: Optional[str] = None,
        client: Optional[str] = None,
        severity: Optional[str] = None,
        variant: Optional[str] = None,
        sort_by: str = "prob_pct",
        sort_order: str = "desc",
        page: int = 1,
        page_size: int = 15,
        allowed_client: Optional[str] = None,
    ) -> Dict[str, Any]:
        mod_key = MODULE_ALIASES.get(module.lower().strip(), "system_health")
        meta = MODULE_META[mod_key]
        self._ensure_models_loaded()
        self._ensure_hydrated()

        with self._lock:
            items = list(self._cache.values())
            last_sync = self._last_sync_wib
            ml_online = self._ml_online
            ml_error = self._ml_error
            is_syncing = self._is_syncing

        if allowed_client:
            items = [d for d in items if (d.get("client_name") or "").lower() == allowed_client.lower()]

        client_options = sorted({d.get("client_name", "-") for d in items if d.get("client_name") and d.get("client_name") != "-"})

        flattened: List[Dict[str, Any]] = []
        for d in items:
            preds = d.get("predictions", {})
            m_pred = preds.get(mod_key) or {"probability": 0.0, "prob_pct": 0.0, "severity": "Normal", "horizon": meta["horizon"]}
            telem = d.get("telemetry", {}).get(mod_key, {})
            recs = [
                r for r in d.get("recommendations", [])
                if (mod_key == "system_health" and ("system" in (r.get("module") or "").lower() or "power" in (r.get("module") or "").lower() or "thermal" in (r.get("module") or "").lower()))
                or (mod_key == "cellular" and "cell" in (r.get("module") or "").lower())
                or (mod_key == "dvr" and ("dvr" in (r.get("module") or "").lower() or "nvr" in (r.get("module") or "").lower() or "storage" in (r.get("module") or "").lower()))
            ]
            flattened.append({
                "gateway_id": d["gateway_id"],
                "device_uuid": d["device_uuid"],
                "location": d["location"],
                "client_name": d["client_name"],
                "variant": d["variant"],
                "vpn_ip": d.get("vpn_ip"),
                "prob_pct": round(float(m_pred.get("prob_pct", 0.0)), 1),
                "probability": float(m_pred.get("probability", 0.0)),
                "severity": m_pred.get("severity", "Normal"),
                "overall_severity": d.get("overall_severity", "Normal"),
                "horizon": m_pred.get("horizon", meta["horizon"]),
                "telemetry": telem,
                "all_predictions": {
                    "system_health": preds.get("system_health", {}),
                    "cellular": preds.get("cellular", {}),
                    "dvr": preds.get("dvr", {}),
                },
                "top_action": recs[0]["action"] if recs else "Kondisi stabil — lanjutkan pemantauan berkala.",
                "recommendations": recs or d.get("recommendations", []),
                "last_telemetry_wib": d.get("last_telemetry_wib", "-"),
                "records_analyzed": d.get("records_analyzed", 0),
            })

        summary_pool = flattened
        if client and not client.lower().startswith("all"):
            summary_pool = [r for r in summary_pool if r["client_name"].lower() == client.lower()]
        if variant and not variant.lower().startswith("all"):
            summary_pool = [r for r in summary_pool if r["variant"].lower() == variant.lower()]

        total_monitored = len(summary_pool)
        crit_cnt = sum(1 for r in summary_pool if r["severity"] == "Critical")
        warn_cnt = sum(1 for r in summary_pool if r["severity"] == "Warning")
        norm_cnt = sum(1 for r in summary_pool if r["severity"] == "Normal")
        avg_prob = round(sum(r["prob_pct"] for r in summary_pool) / total_monitored, 1) if total_monitored else 0.0
        black_cnt = sum(1 for r in summary_pool if "black" in r["variant"].lower())
        white_cnt = sum(1 for r in summary_pool if "white" in r["variant"].lower())

        filtered = summary_pool
        if severity and not severity.lower().startswith("all"):
            sev_low = severity.lower()
            if sev_low in ("attention", "at_risk", "priority"):
                filtered = [r for r in filtered if r["severity"] in ("Critical", "Warning")]
            else:
                filtered = [r for r in filtered if r["severity"].lower() == sev_low]
        if search:
            q = search.strip().lower()
            filtered = [
                r for r in filtered
                if q in r["gateway_id"].lower()
                or q in r["location"].lower()
                or q in r["client_name"].lower()
                or (r.get("vpn_ip") and q in r["vpn_ip"].lower())
            ]

        sev_rank = {"Critical": 3, "Warning": 2, "Normal": 1}
        reverse = (sort_order or "desc").lower() != "asc"

        def sort_key(r: Dict[str, Any]):
            if sort_by == "location":
                return (r["location"].lower(), r["prob_pct"])
            if sort_by == "client_name":
                return (r["client_name"].lower(), r["prob_pct"])
            if sort_by == "variant":
                return (r["variant"].lower(), r["prob_pct"])
            if sort_by == "severity":
                return (sev_rank.get(r["severity"], 0), r["prob_pct"])
            if sort_by == "last_telemetry_wib":
                return (r["last_telemetry_wib"], r["prob_pct"])
            return (r["prob_pct"], sev_rank.get(r["severity"], 0))

        filtered.sort(key=sort_key, reverse=reverse)

        total_items = len(filtered)
        total_pages = max(1, (total_items + page_size - 1) // page_size)
        page = max(1, min(page, total_pages))
        start = (page - 1) * page_size
        end = start + page_size
        page_rows = filtered[start:end]

        return {
            "module": meta,
            "ml_status": {
                "online": ml_online,
                "is_syncing": is_syncing,
                "last_sync": last_sync,
                "error": ml_error,
                "source": "PostgreSQL 72h MQTT → In-Process CatBoost ML",
            },
            "summary": {
                "total": total_monitored,
                "critical": crit_cnt,
                "warning": warn_cnt,
                "normal": norm_cnt,
                "avg_risk_pct": avg_prob,
                "smartbox_black": black_cnt,
                "smartbox_white": white_cnt,
            },
            "client_options": client_options,
            "devices": page_rows,
            "pagination": {
                "total_items": total_items,
                "total_pages": total_pages,
                "current_page": page,
                "page_size": page_size,
                "showing_start": start + 1 if total_items > 0 else 0,
                "showing_end": min(end, total_items),
            },
        }

    def get_device_detail(self, gateway_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_models_loaded()
        self._ensure_hydrated()
        with self._lock:
            entry = self._cache.get(gateway_id)
            if not entry:
                for v in self._cache.values():
                    if v["gateway_id"].lower() == gateway_id.lower() or v["device_uuid"].lower() == gateway_id.lower():
                        entry = v
                        break

        if not entry:
            return None

        trend_48h: List[Dict[str, Any]] = []
        try:
            with engine.connect() as conn:
                rows = conn.execute(text("""
                    WITH dev_anchor AS (
                        SELECT COALESCE(MAX(recorded_at), (NOW() AT TIME ZONE 'UTC')) AS max_ts
                        FROM gateway_telemetry_history
                        WHERE device_id::text = :dev_uuid
                    )
                    SELECT DISTINCT ON (date_trunc('hour', t.recorded_at))
                           (t.recorded_at + interval '7 hours') AS wib_time,
                           t.cpu_percent,
                           t.temperature_c,
                           t.ram_used_mb,
                           t.ram_total_mb,
                           t.disk_used_percent,
                           t.signal_csq,
                           t.signal_rsrp,
                           t.nvr_status,
                           t.cameras_online,
                           t.cameras_total,
                           t.raw_payload::text AS raw_txt
                    FROM gateway_telemetry_history t
                    CROSS JOIN dev_anchor a
                    WHERE t.device_id::text = :dev_uuid
                      AND t.recorded_at >= a.max_ts - interval '48 hours'
                    ORDER BY date_trunc('hour', t.recorded_at) ASC, t.recorded_at DESC
                """), {"dev_uuid": entry["device_uuid"]}).fetchall()

            for r in rows:
                wib_t, cpu_p, temp_c, ram_u, ram_t, disk_p, csq, rsrp, nvr_st, cam_on, cam_tot, raw_txt = r
                ram_pct = round((float(ram_u) / float(ram_t)) * 100, 1) if (ram_u is not None and ram_t) else None
                ping_ms = None
                pkt_loss = None
                hdd_temp = None
                hdd_health = None
                parsed = _safe_parse_json(raw_txt)
                if parsed:
                    dt = (parsed.get("cellular_sim") or {}).get("data_traffic") or {}
                    ping_ms = dt.get("ping_ms")
                    pkt_loss = dt.get("packet_loss_pct")
                    disks = (parsed.get("nvr_surveillance") or {}).get("disks") or []
                    if isinstance(disks, list) and disks:
                        d0 = disks[0] if isinstance(disks[0], dict) else {}
                        hi = d0.get("health_info") if isinstance(d0.get("health_info"), dict) else {}
                        hdd_temp = d0.get("temperature_c") if d0.get("temperature_c") is not None else hi.get("temperature_c")
                        hdd_health = d0.get("health_percent") if d0.get("health_percent") is not None else hi.get("health_percent")

                trend_48h.append({
                    "time": wib_t.strftime("%d/%m %H:%M") if wib_t else "-",
                    "cpu_temp": round(float(temp_c), 1) if temp_c is not None else None,
                    "cpu_percent": round(float(cpu_p), 1) if cpu_p is not None else None,
                    "ram_pct": ram_pct,
                    "disk_pct": round(float(disk_p), 1) if disk_p is not None else None,
                    "csq": int(csq) if csq is not None else None,
                    "rsrp": int(rsrp) if rsrp is not None else None,
                    "ping_ms": round(float(ping_ms), 1) if ping_ms is not None else None,
                    "packet_loss": round(float(pkt_loss), 1) if pkt_loss is not None else None,
                    "hdd_temp": round(float(hdd_temp), 1) if hdd_temp is not None else None,
                    "hdd_health": round(float(hdd_health), 1) if hdd_health is not None else None,
                    "nvr_online": 1 if (nvr_st and str(nvr_st).upper() not in ("FAIL", "OFFLINE", "CRITICAL")) else 0,
                })
        except Exception as e:
            logger.warning(f"Failed to fetch 48h trend for {gateway_id}: {e}")

        return {
            **entry,
            "trend_48h": trend_48h,
        }


predictive_service = PredictiveService()
