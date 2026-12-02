import os
import math
import logging
from typing import Dict, Any, List, Optional
from datetime import datetime
import numpy as np

logger = logging.getLogger("SmartBox-AIOps")

SYS_WARN_TH = 0.65
SYS_CRIT_TH = 0.80

CELL_WARN_TH = 0.70
CELL_CRIT_TH = 0.85

DVR_WARN_TH = 0.65
DVR_CRIT_TH = 0.80

def get_severity(prob: float, warn_th: float, crit_th: float) -> str:
    if prob >= crit_th:
        return "Critical"
    elif prob >= warn_th:
        return "Warning"
    return "Normal"

def calculate_overall_severity(sys_sev: str, cell_sev: str, dvr_sev: str) -> str:
    if sys_sev == "Critical" or cell_sev == "Critical" or dvr_sev == "Critical":
        return "Critical"
    if sys_sev == "Warning" or cell_sev == "Warning" or dvr_sev == "Warning":
        return "Warning"
    return "Normal"

def clean_val(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    if isinstance(val, (float, np.floating)):
        if math.isnan(val) or math.isinf(val):
            return default
        return round(float(val), 2)
    if isinstance(val, (int, np.integer)):
        return int(val)
    return val

DEFAULT_SYS_FEATURES = [
    "is_white", "hour_block", "is_missing_block",
    "temp_mean", "temp_min", "temp_max", "temp_std", "temp_margin_mean",
    "temp_mean_24h", "temp_mean_48h", "temp_min_24h", "temp_slope_24h", "temp_slope_48h",
    "cpu_mean", "cpu_max", "cpu_mean_24h",
    "ram_mean", "ram_max", "ram_mean_24h", "ram_slope_48h",
    "root_mean", "root_max", "root_slope_48h",
    "batt_min", "ac_off_rate",
    "uv_rate", "uv_rate_24h", "uv_rate_48h", "uv_trend_48h",
    "temp_per_cpu",
]

CELL_FEATURES = [
    "is_white", "hour_block", "is_missing_block", "n_logs",
    "csq_mean", "csq_min", "csq_std",
    "ping_mean", "ping_max", "ping_p90",
    "pkt_loss_mean", "loss_100_rate", "non_4g_rate",
    "modem_down_rate", "sim_err_rate", "weak_sig_rate", "net_bad_rate",
    "csq_mean_24h", "csq_mean_48h", "csq_min_24h", "csq_slope_24h", "csq_slope_48h",
    "ping_mean_24h", "ping_slope_48h",
    "pkt_loss_24h", "pkt_loss_48h",
    "loss_100_rate_24h", "loss_100_trend_48h",
    "modem_down_24h", "modem_down_48h",
    "sim_err_24h", "weak_sig_24h", "net_bad_24h", "net_bad_48h",
    "missing_count_48h", "gangguan_count_48h"
]

DVR_FEATURES = [
    "is_white", "hour_block", "is_missing_block", "n_logs",
    "nvr_down_rate", "hdd_bad_rate", "rec_stop_rate", "has_rec_fail_rate",
    "hdd_health_min", "hdd_temp_mean", "hdd_temp_max",
    "bad_sectors_max", "pending_sectors_max", "read_errors_max", "power_on_hours_max",
    "cam_online_ratio_mean", "min_since_rec_max",
    "nvr_down_24h", "nvr_down_48h",
    "hdd_bad_24h", "rec_stop_24h", "rec_stop_48h", "has_rec_fail_24h",
    "hdd_temp_mean_24h", "hdd_temp_slope_48h",
    "hdd_health_drop_48h", "bad_sectors_delta_48h", "read_errors_delta_48h",
    "cam_ratio_24h", "missing_count_48h", "gangguan_count_48h"
]

import pandas as pd

MODULE_CONFIG = {
    "system_health": {"warn": SYS_WARN_TH, "crit": SYS_CRIT_TH, "horizon": "72–96 jam"},
    "cellular": {"warn": CELL_WARN_TH, "crit": CELL_CRIT_TH, "horizon": "24–48 jam"},
    "dvr": {"warn": DVR_WARN_TH, "crit": DVR_CRIT_TH, "horizon": "72–96 jam"},
}

class AppState:
    def __init__(self):
        self.models: Dict[str, Any] = {}
        self.feature_names: Dict[str, List[str]] = {
            "system_health": DEFAULT_SYS_FEATURES,
            "cellular": CELL_FEATURES,
            "dvr": DVR_FEATURES,
        }
        self.devices_cache: List[Dict[str, Any]] = []
        self.raw_telemetry_buffer: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        self.last_sync: str = datetime.now().strftime("%d %b %Y, %H:%M:%S WIB")
        self.is_mock_data: bool = False

state = AppState()

APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BACKEND_DIR = os.path.dirname(APP_DIR)
PROJECT_DIR = os.path.dirname(BACKEND_DIR)

def find_model_path(candidates: List[str]) -> Optional[str]:
    env_dir = os.getenv("ML_MODEL_DIR", "").strip()
    search_roots = [
        env_dir,
        os.path.join(APP_DIR, "ml_models"),
        os.path.join(PROJECT_DIR, "ml", "model-service", "models"),
        os.path.join(PROJECT_DIR, "ml", "models"),
        BACKEND_DIR,
    ]
    for root in search_roots:
        if not root:
            continue
        for path in candidates:
            fname = os.path.basename(path)
            p1 = os.path.join(root, fname)
            if os.path.exists(p1):
                return p1
            p2 = os.path.join(root, path)
            if os.path.exists(p2):
                return p2
    for path in candidates:
        if os.path.exists(path):
            return path
    return None

def load_models_at_startup():
    try:
        from catboost import CatBoostClassifier
    except ImportError:
        logger.warning("Package 'catboost' belum terinstall. Menggunakan mock inference fallback.")
        return

    sys_path = find_model_path([
        "models/catboost_sys_health.cbm",
        "models/catboost_system_health.cbm",
        "output/catboost_sys_health.cbm",
        "output/catboost_system_health.cbm",
        "./catboost_sys_health.cbm",
        "./catboost_system_health.cbm"
    ])
    if sys_path:
        try:
            m = CatBoostClassifier()
            m.load_model(sys_path)
            state.models["system_health"] = m
            if hasattr(m, "feature_names_") and m.feature_names_:
                state.feature_names["system_health"] = list(m.feature_names_)
            logger.info(f"Loaded System Health model from {sys_path} with {len(state.feature_names['system_health'])} features")
        except Exception as e:
            logger.error(f"Gagal memuat {sys_path}: {e}")
    else:
        logger.warning("Model System Health .cbm tidak ditemukan di ./models/ atau ./output/")

    cell_path = find_model_path([
        "models/catboost_cellular.cbm",
        "output/catboost_cellular.cbm",
        "./catboost_cellular.cbm"
    ])
    if cell_path:
        try:
            m = CatBoostClassifier()
            m.load_model(cell_path)
            state.models["cellular"] = m
            if hasattr(m, "feature_names_") and m.feature_names_:
                state.feature_names["cellular"] = list(m.feature_names_)
            logger.info(f"Loaded Cellular model from {cell_path} with {len(state.feature_names['cellular'])} features")
        except Exception as e:
            logger.error(f"Gagal memuat {cell_path}: {e}")
    else:
        logger.warning("Model Cellular .cbm tidak ditemukan di ./models/ atau ./output/")

    dvr_path = find_model_path([
        "models/catboost_dvr.cbm",
        "output/catboost_dvr.cbm",
        "./catboost_dvr.cbm"
    ])
    if dvr_path:
        try:
            m = CatBoostClassifier()
            m.load_model(dvr_path)
            state.models["dvr"] = m
            if hasattr(m, "feature_names_") and m.feature_names_:
                state.feature_names["dvr"] = list(m.feature_names_)
            logger.info(f"Loaded DVR model from {dvr_path} with {len(state.feature_names['dvr'])} features")
        except Exception as e:
            logger.error(f"Gagal memuat {dvr_path}: {e}")
    else:
        logger.warning("Model DVR .cbm tidak ditemukan di ./models/ atau ./output/")

def run_module_prediction(module: str, features: Dict[str, Any], missing_fill: Any = np.nan) -> Dict[str, Any]:
    if module not in MODULE_CONFIG:
        raise ValueError(f"Modul tidak valid: {module}")

    expected_features = state.feature_names.get(module, [])
    row_data = {feat: features.get(feat, missing_fill) for feat in expected_features}
    df_single = pd.DataFrame([row_data])[expected_features]

    model = state.models.get(module)
    if model is not None:
        prob = float(model.predict_proba(df_single)[0, 1])
    else:
        vals = [float(v) for v in row_data.values() if isinstance(v, (int, float, np.integer, np.floating)) and not math.isnan(float(v))]
        prob = float(np.clip(np.mean(vals) / 100.0, 0.05, 0.95)) if vals else 0.5

    cfg = MODULE_CONFIG[module]
    sev = get_severity(prob, cfg["warn"], cfg["crit"])
    received_count = sum(1 for k in expected_features if k in features and features[k] is not None and not (isinstance(features[k], float) and math.isnan(features[k])))

    return {
        "module": module,
        "probability": round(prob, 4),
        "prob_pct": round(prob * 100, 2),
        "severity": sev,
        "horizon": cfg["horizon"],
        "thresholds": {"warning": cfg["warn"], "critical": cfg["crit"]},
        "features_received": received_count,
        "features_expected": len(expected_features),
    }
