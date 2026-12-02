import json
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd

WIB_TZ = timezone(timedelta(hours=7))

def get_nested(d: Dict[str, Any], *paths: Tuple[str, ...], default: Any = np.nan) -> Any:
    for p in paths:
        cur: Any = d
        ok = True
        for k in p:
            if isinstance(cur, dict) and k in cur and cur[k] is not None:
                cur = cur[k]
            else:
                ok = False
                break
        if ok:
            return cur
    return default

def to_bool_num(val: Any, extra_true: Tuple[str, ...] = (), extra_false: Tuple[str, ...] = ()) -> Any:
    if val is None or (isinstance(val, float) and np.isnan(val)):
        return np.nan
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float, np.integer, np.floating)):
        return int(val != 0)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "online", "connected", "up", "ok") or s in extra_true:
        return 1
    if s in ("0", "false", "no", "offline", "disconnected", "down", "error", "fail") or s in extra_false:
        return 0
    return np.nan

def extract_root_pct(flash_obj: Any) -> Any:
    if not isinstance(flash_obj, dict):
        return np.nan
    parts = flash_obj.get("partitions")
    if isinstance(parts, list):
        for p in parts:
            if not isinstance(p, dict):
                continue
            mp = str(p.get("mountpoint") or p.get("mount") or p.get("path") or p.get("name") or "")
            if mp in ("/", "root", "/root"):
                for k in ("used_percent", "usage_percent", "percent", "use_pct", "used_pct"):
                    if p.get(k) is not None:
                        return p.get(k)
        for p in parts:
            if isinstance(p, dict):
                for k in ("used_percent", "usage_percent", "percent", "use_pct", "used_pct"):
                    if p.get(k) is not None:
                        return p.get(k)
    elif isinstance(parts, dict):
        root_p = parts.get("/") or parts.get("root") or next(iter(parts.values()), {})
        if isinstance(root_p, dict):
            for k in ("used_percent", "usage_percent", "percent", "use_pct", "used_pct"):
                if root_p.get(k) is not None:
                    return root_p.get(k)
    return np.nan

def normalize_variant(dev_type: Any) -> str:
    s = str(dev_type or "Unknown").strip()
    low = s.lower()
    if "putih" in low or "white" in low:
        return "SmartBox White"
    if "hitam" in low or "black" in low:
        return "SmartBox Black"
    return s

def unwrap_payload(rec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(rec, dict):
        return None
    payload = rec.get("raw_payload") or rec.get("payload") or rec
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            return None
    if not isinstance(payload, dict):
        return None
    return payload

def parse_timestamp_wib(ts_val: Any) -> pd.Timestamp:
    if ts_val is None or ts_val == "":
        return pd.Timestamp(datetime.now(WIB_TZ).replace(tzinfo=None))
    parsed = pd.to_datetime(ts_val, errors="coerce", utc=True)
    if pd.isna(parsed):
        return pd.Timestamp(datetime.now(WIB_TZ).replace(tzinfo=None))
    return parsed.tz_convert("Asia/Jakarta").tz_localize(None)

def extract_common_meta(rec: Dict[str, Any], payload: Dict[str, Any], fallback_gw: str = "", fallback_site: str = "", fallback_type: str = "Unknown") -> Tuple[str, str, str, pd.Timestamp]:
    gw = str(payload.get("device_id") or payload.get("gateway") or rec.get("device_id") or rec.get("gateway") or fallback_gw or "unknown-gateway")
    site = str(payload.get("site_name") or payload.get("location_name") or payload.get("site") or payload.get("location") or rec.get("site") or rec.get("location") or fallback_site or gw).replace("_", " ")
    raw_type = payload.get("variant") or payload.get("pqube_variant") or payload.get("pqube_type") or payload.get("flag") or rec.get("variant") or rec.get("type") or fallback_type
    ts_raw = rec.get("recorded_at_utc") or payload.get("recorded_at_utc") or payload.get("recorded_at") or rec.get("timestamp_wib") or rec.get("ts") or payload.get("ts")
    return gw, site, normalize_variant(raw_type), parse_timestamp_wib(ts_raw)

def normalize_records_input(data: Any) -> List[Dict[str, Any]]:
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("records", "data", "messages"):
            if isinstance(data.get(key), list):
                return [r for r in data[key] if isinstance(r, dict)]
        return [data]
    return []

def parse_sys_record(rec: Dict[str, Any], fallback_gw: str = "", fallback_site: str = "", fallback_type: str = "Unknown") -> Optional[Dict[str, Any]]:
    payload = unwrap_payload(rec)
    if payload is None:
        return None
    gw, site, dev_type, ts = extract_common_meta(rec, payload, fallback_gw, fallback_site, fallback_type)

    cpu = get_nested(
        payload,
        ("gateway_system", "cpu", "usage_percent"),
        ("gateway_system", "cpu", "percent"),
        ("gateway_system", "cpu", "usage"),
        ("gateway_system", "cpu", "load_percent"),
        ("gateway_system", "cpu", "cpu_percent"),
        ("cpu_pct",),
        ("cpu_usage_pct",),
        ("cpu_usage",),
    )
    temp = get_nested(
        payload,
        ("gateway_system", "cpu", "temperature_c"),
        ("gateway_system", "cpu", "temp_c"),
        ("gateway_system", "cpu", "temperature"),
        ("gateway_system", "cpu", "temp"),
        ("gateway_system", "hardware", "temp_c"),
        ("gateway_system", "hardware", "temperature_c"),
        ("temp_c",),
        ("cpu_temp_c",),
        ("cpu_temp",),
    )
    ram = get_nested(
        payload,
        ("gateway_system", "memory", "used_percent"),
        ("gateway_system", "memory", "usage_percent"),
        ("gateway_system", "memory", "percent"),
        ("gateway_system", "memory", "ram_percent"),
        ("ram_pct",),
        ("ram_usage_pct",),
        ("ram_usage",),
    )
    root = extract_root_pct(payload.get("flash_storage"))
    if pd.isna(root):
        root = get_nested(payload, ("root_pct",), ("root_storage_pct",), ("storage_usage",))

    batt = get_nested(payload, ("power_source", "battery_percent"), ("batt_pct",), ("battery_pct",))
    ac = get_nested(payload, ("power_source", "is_mains_online"), ("ac_on",), ("ac_power",), default=np.nan)
    uv = get_nested(
        payload,
        ("power_throttled", "undervoltage_now"),
        ("power_source", "undervoltage_now"),
        ("uv_now",),
        ("undervoltage_now",),
        ("undervoltage",),
        default=np.nan,
    )

    if all(pd.isna(v) for v in (cpu, temp, ram, root, batt, ac, uv)):
        return None

    return {
        "gateway": gw,
        "site": site,
        "type": dev_type,
        "ts": ts,
        "cpu_pct": pd.to_numeric(cpu, errors="coerce"),
        "temp_c": pd.to_numeric(temp, errors="coerce"),
        "ram_pct": pd.to_numeric(ram, errors="coerce"),
        "root_pct": pd.to_numeric(root, errors="coerce"),
        "batt_pct": pd.to_numeric(batt, errors="coerce"),
        "ac_on": to_bool_num(ac),
        "uv_now": to_bool_num(uv),
    }

def parse_cell_record(rec: Dict[str, Any], fallback_gw: str = "", fallback_site: str = "", fallback_type: str = "Unknown") -> Optional[Dict[str, Any]]:
    payload = unwrap_payload(rec)
    if payload is None:
        return None
    gw, site, dev_type, ts = extract_common_meta(rec, payload, fallback_gw, fallback_site, fallback_type)

    csq = get_nested(payload, ("cellular_sim", "signal", "csq"), ("csq",), ("signal_csq",))
    ping_ms = get_nested(payload, ("cellular_sim", "data_traffic", "ping_ms"), ("ping_ms",))
    pkt_loss = get_nested(payload, ("cellular_sim", "data_traffic", "packet_loss_pct"), ("pkt_loss",), ("packet_loss_pct",))
    cell_online = get_nested(payload, ("cellular_sim", "connection_status"), ("cell_online",), ("status",), default=np.nan)
    sim_ok = get_nested(payload, ("cellular_sim", "sim_inserted"), ("sim_ok",), ("sim_status",), default=np.nan)
    net_type = get_nested(payload, ("cellular_sim", "network_mode"), ("net_type",), default="4G LTE")
    operator = get_nested(payload, ("cellular_sim", "operator"), ("operator",), ("provider",), default="")

    modem_ok = get_nested(payload, ("modem_usb", "connected"), ("modem_ok",), ("cpu_modem",), default=np.nan)
    link_up = get_nested(payload, ("modem_usb", "service_status", "link_up"), ("link_up",), default=np.nan)
    daemon_ok = get_nested(payload, ("modem_usb", "service_status", "is_daemon_running"), ("daemon_ok",), default=np.nan)

    if all(pd.isna(v) for v in (csq, ping_ms, pkt_loss, modem_ok, link_up, daemon_ok)):
        return None

    return {
        "gateway": gw,
        "site": site,
        "type": dev_type,
        "ts": ts,
        "csq": pd.to_numeric(csq, errors="coerce"),
        "ping_ms": pd.to_numeric(ping_ms, errors="coerce"),
        "pkt_loss": pd.to_numeric(pkt_loss, errors="coerce"),
        "cell_online": to_bool_num(cell_online, extra_true=("ready", "active")),
        "sim_ok": to_bool_num(sim_ok, extra_true=("ready", "active"), extra_false=("absent", "missing", "inactive")),
        "net_type": str(net_type).strip().upper() if pd.notna(net_type) else "",
        "operator": str(operator).strip().upper() if pd.notna(operator) else "",
        "modem_ok": to_bool_num(modem_ok, extra_true=("ready", "active"), extra_false=("no response",)),
        "link_up": to_bool_num(link_up, extra_true=("ready", "active")),
        "daemon_ok": to_bool_num(daemon_ok, extra_true=("ready", "active")),
    }

def parse_dvr_record(rec: Dict[str, Any], fallback_gw: str = "", fallback_site: str = "", fallback_type: str = "Unknown") -> Optional[Dict[str, Any]]:
    payload = unwrap_payload(rec)
    if payload is None:
        return None
    gw, site, dev_type, ts = extract_common_meta(rec, payload, fallback_gw, fallback_site, fallback_type)

    nvr = payload.get("nvr_surveillance")
    if isinstance(nvr, dict):
        nvr_conn = to_bool_num(nvr.get("connected"))
        nvr_status = str(nvr.get("status") or "").upper()
        has_writable = to_bool_num(nvr.get("has_writable_hdd"))

        disks = nvr.get("disks") or []
        if isinstance(disks, list) and len(disks) > 0:
            health_pcts, temps, bads, pends, uncorrs, reads, pohs = [], [], [], [], [], [], []
            hdd_err = 0
            for d in disks:
                if not isinstance(d, dict):
                    continue
                hi = d.get("health_info") if isinstance(d.get("health_info"), dict) else {}
                st_raw = str(d.get("status_raw") or "").lower()
                h_badge = str(d.get("health_badge") or hi.get("health_badge") or "").upper()
                if st_raw in ("error", "fail", "abnormal", "unformatted") or h_badge == "FAIL":
                    hdd_err = 1

                for lst, val in [
                    (health_pcts, d.get("health_percent") if d.get("health_percent") is not None else hi.get("health_percent")),
                    (temps, d.get("temperature_c") if d.get("temperature_c") is not None else hi.get("temperature_c")),
                    (bads, d.get("bad_sectors") if d.get("bad_sectors") is not None else hi.get("bad_sectors")),
                    (pends, d.get("pending_sectors") if d.get("pending_sectors") is not None else hi.get("pending_sectors")),
                    (uncorrs, d.get("uncorrectable_sectors") if d.get("uncorrectable_sectors") is not None else hi.get("uncorrectable_sectors")),
                    (reads, hi.get("read_errors") if hi.get("read_errors") is not None else d.get("read_errors")),
                    (pohs, d.get("power_on_hours") if d.get("power_on_hours") is not None else hi.get("power_on_hours")),
                ]:
                    if val is not None:
                        lst.append(val)

            hdd_health_pct = min(health_pcts) if health_pcts else np.nan
            hdd_temp_c = max(temps) if temps else np.nan
            bad_sectors = sum(bads) if bads else np.nan
            pending_sectors = sum(pends) if pends else np.nan
            uncorr_sectors = sum(uncorrs) if uncorrs else np.nan
            read_errors = sum(reads) if reads else np.nan
            power_on_hours = max(pohs) if pohs else np.nan
        else:
            hdd_err = np.nan
            hdd_health_pct = hdd_temp_c = bad_sectors = pending_sectors = uncorr_sectors = read_errors = power_on_hours = np.nan

        cams = nvr.get("cameras") if isinstance(nvr.get("cameras"), dict) else {}
        cam_total = cams.get("total_cameras")
        cam_online = cams.get("online_count")
        cam_offline = cams.get("offline_count")

        rec_obj = nvr.get("recording") if isinstance(nvr.get("recording"), dict) else {}
        is_rec = to_bool_num(rec_obj.get("is_recording"))
        has_rec_fail = to_bool_num(rec_obj.get("has_camera_recording_failure"))
        is_stalled = to_bool_num(rec_obj.get("is_stalled"))
        cams_rec_cnt = rec_obj.get("cameras_recording_count")
        today_segs = rec_obj.get("today_segments_count")
        min_since_rec = rec_obj.get("minutes_since_last_record")
    else:
        nvr_conn = to_bool_num(get_nested(payload, ("nvr_conn",), ("dvr_status",), ("cpu_dvr",), default=np.nan), extra_false=("not connected",))
        nvr_status = str(payload.get("nvr_status") or payload.get("dvr_status") or "").upper()
        has_writable = to_bool_num(payload.get("has_writable_hdd"))
        hdd_err = to_bool_num(payload.get("hdd_err"))
        hdd_health_pct = get_nested(payload, ("hdd_health_pct",), ("hdd_health",))
        hdd_temp_c = get_nested(payload, ("hdd_temp_c",), ("hdd_temp",))
        bad_sectors = get_nested(payload, ("bad_sectors",), ("bad_sector_count",))
        pending_sectors = payload.get("pending_sectors", np.nan)
        uncorr_sectors = payload.get("uncorr_sectors", np.nan)
        read_errors = payload.get("read_errors", np.nan)
        power_on_hours = payload.get("power_on_hours", np.nan)
        cam_total = get_nested(payload, ("cam_total",), ("max_cameras",))
        cam_online = get_nested(payload, ("cam_online",), ("active_cameras",))
        cam_offline = payload.get("cam_offline", np.nan)
        is_rec = to_bool_num(payload.get("is_recording", np.nan))
        has_rec_fail = to_bool_num(get_nested(payload, ("has_rec_fail",), ("recording_failed",), default=np.nan))
        is_stalled = to_bool_num(payload.get("is_stalled", np.nan))
        cams_rec_cnt = payload.get("cams_rec_cnt", np.nan)
        today_segs = payload.get("today_segs", np.nan)
        min_since_rec = payload.get("min_since_rec", np.nan)

        if all(pd.isna(v) for v in (nvr_conn, hdd_health_pct, hdd_temp_c, bad_sectors, cam_online, is_rec)):
            return None

    return {
        "gateway": gw,
        "site": site,
        "type": dev_type,
        "ts": ts,
        "nvr_conn": nvr_conn,
        "nvr_status": nvr_status,
        "has_writable_hdd": has_writable,
        "hdd_err": hdd_err,
        "hdd_health_pct": pd.to_numeric(hdd_health_pct, errors="coerce"),
        "hdd_temp_c": pd.to_numeric(hdd_temp_c, errors="coerce"),
        "bad_sectors": pd.to_numeric(bad_sectors, errors="coerce"),
        "pending_sectors": pd.to_numeric(pending_sectors, errors="coerce"),
        "uncorr_sectors": pd.to_numeric(uncorr_sectors, errors="coerce"),
        "read_errors": pd.to_numeric(read_errors, errors="coerce"),
        "power_on_hours": pd.to_numeric(power_on_hours, errors="coerce"),
        "cam_total": pd.to_numeric(cam_total, errors="coerce"),
        "cam_online": pd.to_numeric(cam_online, errors="coerce"),
        "cam_offline": pd.to_numeric(cam_offline, errors="coerce"),
        "is_recording": is_rec,
        "has_rec_fail": has_rec_fail,
        "is_stalled": is_stalled,
        "cams_rec_cnt": pd.to_numeric(cams_rec_cnt, errors="coerce"),
        "today_segs": pd.to_numeric(today_segs, errors="coerce"),
        "min_since_rec": pd.to_numeric(min_since_rec, errors="coerce"),
    }

def _align_gateway_grid(g: pd.DataFrame, gw: str, count_col: str) -> pd.DataFrame:
    g = g.sort_values(["block_ts", count_col]).drop_duplicates(subset=["block_ts"], keep="last")
    full_idx = pd.date_range(g["block_ts"].min(), g["block_ts"].max(), freq="6h")
    g = g.set_index("block_ts").reindex(full_idx)
    g.index.name = "block_ts"
    g["gateway"] = gw
    g["site"] = g["site"].ffill().bfill()
    g["type"] = g["type"].ffill().bfill()
    g["is_white"] = g["is_white"].ffill().bfill()
    g["is_missing_block"] = g[count_col].isna().astype(int)
    g[count_col] = g[count_col].fillna(0)
    return g

def _row_to_feature_dict(row: pd.Series, feature_cols: List[str]) -> Dict[str, Any]:
    features: Dict[str, Any] = {}
    for col in feature_cols:
        val = row.get(col, np.nan)
        if pd.isna(val):
            features[col] = np.nan
        elif isinstance(val, (np.integer, int)):
            features[col] = int(val)
        else:
            features[col] = float(val)
    return features

def preprocess_sys_records(records: List[Dict[str, Any]], feature_cols: List[str]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    if not records:
        return None
    raw_sys = pd.DataFrame(records).drop_duplicates(subset=["gateway", "ts"]).sort_values(["gateway", "ts"]).reset_index(drop=True)
    if raw_sys.empty:
        return None

    raw_sys["flag_overheat"] = raw_sys["temp_c"] >= 80
    raw_sys["flag_cpu_ram"] = (raw_sys["cpu_pct"] >= 90) | (raw_sys["ram_pct"] >= 85)
    raw_sys["flag_root"] = raw_sys["root_pct"] >= 92
    raw_sys["flag_uv"] = raw_sys["uv_now"] == 1
    raw_sys["flag_batt"] = (raw_sys["ac_on"] == 0) & (raw_sys["batt_pct"] <= 20)

    df_prep = raw_sys.copy()
    df_prep["block_ts"] = df_prep["ts"].dt.floor("6h")
    df_prep["crit_temp"] = 80.0
    df_prep["temp_margin"] = df_prep["crit_temp"] - df_prep["temp_c"]

    blocks = (
        df_prep.groupby(["gateway", "site", "type", "block_ts"])
        .agg(
            log_count=("ts", "count"),
            temp_mean=("temp_c", "mean"),
            temp_min=("temp_c", "min"),
            temp_max=("temp_c", "max"),
            temp_std=("temp_c", "std"),
            temp_margin_mean=("temp_margin", "mean"),
            cpu_mean=("cpu_pct", "mean"),
            cpu_max=("cpu_pct", "max"),
            ram_mean=("ram_pct", "mean"),
            ram_max=("ram_pct", "max"),
            root_mean=("root_pct", "mean"),
            root_max=("root_pct", "max"),
            batt_min=("batt_pct", "min"),
            ac_off_rate=("ac_on", lambda s: (s == 0).mean() if s.notna().any() else 0.0),
            uv_rate=("uv_now", lambda s: (s == 1).mean() if s.notna().any() else 0.0),
            pct_overheat=("flag_overheat", "mean"),
            pct_cpu_ram=("flag_cpu_ram", "mean"),
            pct_root=("flag_root", "mean"),
            pct_batt=("flag_batt", "mean"),
        )
        .reset_index()
        .sort_values(["gateway", "block_ts"])
        .reset_index(drop=True)
    )

    blocks["temp_std"] = blocks["temp_std"].fillna(0.0)
    blocks["is_white"] = (blocks["type"] == "SmartBox White").astype(int)
    blocks["block_gangguan"] = (
        (blocks["pct_overheat"] >= 0.30)
        | (blocks["uv_rate"] >= 0.15)
        | (blocks["root_mean"] >= 92.0)
        | (blocks["pct_cpu_ram"] >= 0.30)
        | (blocks["pct_batt"] >= 0.20)
    ).astype(int)

    gw = str(blocks["gateway"].iloc[0])
    g = _align_gateway_grid(blocks, gw, "log_count")

    num_cols = [
        "temp_mean", "temp_min", "temp_max", "temp_std", "temp_margin_mean",
        "cpu_mean", "cpu_max", "ram_mean", "ram_max", "root_mean", "root_max",
        "batt_min", "ac_off_rate", "uv_rate", "pct_overheat", "pct_cpu_ram", "pct_root", "pct_batt",
    ]
    g[num_cols] = g[num_cols].ffill(limit=2)
    g["block_gangguan"] = g["block_gangguan"].fillna(0).astype(int)

    g["temp_mean_24h"] = g["temp_mean"].rolling(4, min_periods=1).mean()
    g["temp_mean_48h"] = g["temp_mean"].rolling(8, min_periods=1).mean()
    g["temp_min_24h"] = g["temp_min"].rolling(4, min_periods=1).min()
    g["temp_slope_24h"] = g["temp_mean"] - g["temp_mean"].shift(4)
    g["temp_slope_48h"] = g["temp_mean"] - g["temp_mean"].shift(8)

    g["cpu_mean_24h"] = g["cpu_mean"].rolling(4, min_periods=1).mean()
    g["ram_mean_24h"] = g["ram_mean"].rolling(4, min_periods=1).mean()
    g["ram_slope_48h"] = g["ram_mean"] - g["ram_mean"].shift(8)
    g["root_slope_48h"] = g["root_mean"] - g["root_mean"].shift(8)

    g["uv_rate_24h"] = g["uv_rate"].rolling(4, min_periods=1).mean()
    g["uv_rate_48h"] = g["uv_rate"].rolling(8, min_periods=1).mean()
    g["uv_trend_48h"] = g["uv_rate_24h"] - g["uv_rate_24h"].shift(4)

    g["temp_per_cpu"] = g["temp_mean"] / (g["cpu_mean"].fillna(0) + 1.0)
    g["hour_block"] = g.index.hour

    latest_feat_row = g.iloc[-1]
    latest_raw = raw_sys.iloc[-1]

    metrics = {
        "cpu_temp_c": round(float(latest_raw["temp_c"]), 1) if pd.notna(latest_raw["temp_c"]) else 52.0,
        "cpu_usage_pct": round(float(latest_raw["cpu_pct"]), 1) if pd.notna(latest_raw["cpu_pct"]) else 24.0,
        "ram_usage_pct": round(float(latest_raw["ram_pct"]), 1) if pd.notna(latest_raw["ram_pct"]) else 42.0,
        "root_storage_pct": round(float(latest_raw["root_pct"]), 1) if pd.notna(latest_raw["root_pct"]) else 46.0,
        "undervoltage_now": bool(latest_raw["uv_now"] == 1) if pd.notna(latest_raw["uv_now"]) else False,
        "undervoltage_count_24h": int((raw_sys["uv_now"] == 1).sum()),
        "ac_power": "Online" if pd.isna(latest_raw["ac_on"]) or latest_raw["ac_on"] == 1 else "Offline (Baterai)",
        "battery_pct": int(latest_raw["batt_pct"]) if pd.notna(latest_raw["batt_pct"]) else 100,
    }
    return _row_to_feature_dict(latest_feat_row, feature_cols), metrics

def preprocess_cell_records(records: List[Dict[str, Any]], feature_cols: List[str]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    if not records:
        return None
    raw_cell = pd.DataFrame(records).drop_duplicates(subset=["gateway", "ts"]).sort_values(["gateway", "ts"]).reset_index(drop=True)
    if raw_cell.empty:
        return None

    raw_cell["csq_clean"] = np.where((raw_cell["csq"] >= 0) & (raw_cell["csq"] <= 31), raw_cell["csq"], np.nan)
    raw_cell["flag_modem_down"] = (raw_cell["modem_ok"] == 0) | (raw_cell["link_up"] == 0) | (raw_cell["daemon_ok"] == 0)
    raw_cell["flag_cell_offline"] = raw_cell["cell_online"] == 0
    raw_cell["flag_sim_err"] = raw_cell["sim_ok"] == 0
    raw_cell["flag_weak_signal"] = (raw_cell["csq"] <= 9) | (raw_cell["csq"] == 99)
    raw_cell["flag_net_bad"] = (raw_cell["pkt_loss"] >= 20) | (raw_cell["ping_ms"] >= 500)
    raw_cell["is_gangguan"] = raw_cell[
        ["flag_modem_down", "flag_cell_offline", "flag_sim_err", "flag_weak_signal", "flag_net_bad"]
    ].any(axis=1)

    df_c = raw_cell.copy()
    df_c["block_ts"] = df_c["ts"].dt.floor("6h")
    df_c["is_white"] = (df_c["type"] == "SmartBox White").astype(int)
    df_c["is_non_4g"] = (~df_c["net_type"].str.contains("4G|LTE", na=False)).astype(int)
    df_c["is_loss_100"] = (df_c["pkt_loss"] >= 100).astype(int)

    agg_cell = (
        df_c.groupby(["gateway", "block_ts"], as_index=False)
        .agg(
            site=("site", lambda x: x.mode().iloc[0] if len(x.mode()) > 0 else x.iloc[0]),
            type=("type", "first"),
            is_white=("is_white", "first"),
            n_logs=("ts", "count"),
            csq_mean=("csq_clean", "mean"),
            csq_min=("csq_clean", "min"),
            csq_std=("csq_clean", "std"),
            ping_mean=("ping_ms", "mean"),
            ping_max=("ping_ms", "max"),
            ping_p90=("ping_ms", lambda x: x.quantile(0.90) if x.notna().any() else np.nan),
            pkt_loss_mean=("pkt_loss", "mean"),
            loss_100_rate=("is_loss_100", "mean"),
            non_4g_rate=("is_non_4g", "mean"),
            modem_down_rate=("flag_modem_down", "mean"),
            sim_err_rate=("flag_sim_err", "mean"),
            weak_sig_rate=("flag_weak_signal", "mean"),
            net_bad_rate=("flag_net_bad", "mean"),
        )
    )

    gw = str(agg_cell["gateway"].iloc[0])
    g = _align_gateway_grid(agg_cell, gw, "n_logs")

    g["block_gangguan"] = (
        (g["modem_down_rate"] >= 0.15)
        | (g["sim_err_rate"] >= 0.15)
        | (g["weak_sig_rate"] >= 0.25)
        | (g["loss_100_rate"] >= 0.15)
    ).astype(int)
    g["hour_block"] = g.index.hour

    g["csq_mean_24h"] = g["csq_mean"].rolling(4, min_periods=1).mean()
    g["csq_mean_48h"] = g["csq_mean"].rolling(8, min_periods=1).mean()
    g["csq_min_24h"] = g["csq_min"].rolling(4, min_periods=1).min()
    g["csq_slope_24h"] = g["csq_mean"] - g["csq_mean"].shift(4)
    g["csq_slope_48h"] = g["csq_mean"] - g["csq_mean"].shift(8)

    g["ping_mean_24h"] = g["ping_mean"].rolling(4, min_periods=1).mean()
    g["ping_slope_48h"] = g["ping_mean"] - g["ping_mean"].shift(8)

    g["pkt_loss_24h"] = g["pkt_loss_mean"].rolling(4, min_periods=1).mean()
    g["pkt_loss_48h"] = g["pkt_loss_mean"].rolling(8, min_periods=1).mean()
    g["loss_100_rate_24h"] = g["loss_100_rate"].rolling(4, min_periods=1).mean()
    g["loss_100_trend_48h"] = g["loss_100_rate_24h"] - g["loss_100_rate"].rolling(8, min_periods=1).mean()

    g["modem_down_24h"] = g["modem_down_rate"].rolling(4, min_periods=1).mean()
    g["modem_down_48h"] = g["modem_down_rate"].rolling(8, min_periods=1).mean()
    g["sim_err_24h"] = g["sim_err_rate"].rolling(4, min_periods=1).mean()
    g["weak_sig_24h"] = g["weak_sig_rate"].rolling(4, min_periods=1).mean()
    g["net_bad_24h"] = g["net_bad_rate"].rolling(4, min_periods=1).mean()
    g["net_bad_48h"] = g["net_bad_rate"].rolling(8, min_periods=1).mean()

    g["missing_count_48h"] = g["is_missing_block"].rolling(8, min_periods=1).sum()
    g["gangguan_count_48h"] = g["block_gangguan"].rolling(8, min_periods=1).sum()

    latest_feat_row = g.iloc[-1]
    latest_raw = raw_cell.iloc[-1]
    csq_val = int(latest_raw["csq_clean"]) if pd.notna(latest_raw["csq_clean"]) else 0

    metrics = {
        "csq": csq_val,
        "ping_ms": int(latest_raw["ping_ms"]) if pd.notna(latest_raw["ping_ms"]) else 0,
        "packet_loss_pct": round(float(latest_raw["pkt_loss"]), 1) if pd.notna(latest_raw["pkt_loss"]) else 0.0,
        "modem_down_ratio": round(float(latest_feat_row["modem_down_rate"]), 2) if pd.notna(latest_feat_row["modem_down_rate"]) else 0.0,
        "operator": latest_raw["operator"] or "Telkomsel IoT",
        "net_type": latest_raw["net_type"] or "4G LTE",
        "reconnect_count_24h": int(raw_cell["flag_modem_down"].sum()),
    }
    return _row_to_feature_dict(latest_feat_row, feature_cols), metrics

def preprocess_dvr_records(records: List[Dict[str, Any]], feature_cols: List[str]) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
    if not records:
        return None
    raw_dvr = pd.DataFrame(records).drop_duplicates(subset=["gateway", "ts"]).sort_values(["gateway", "ts"]).reset_index(drop=True)
    if raw_dvr.empty:
        return None

    raw_dvr["flag_nvr_down"] = raw_dvr["nvr_conn"] == 0
    df_d = raw_dvr.copy()
    df_d["block_ts"] = df_d["ts"].dt.floor("6h")
    df_d["is_white"] = (df_d["type"] == "SmartBox White").astype(int)
    df_d["hdd_temp_clean"] = np.where(df_d["hdd_temp_c"] > 0, df_d["hdd_temp_c"], np.nan)

    max_cam_per_gw = df_d.groupby("gateway")["cam_online"].transform("max")
    df_d["cam_online_ratio"] = np.where(max_cam_per_gw > 0, df_d["cam_online"] / max_cam_per_gw, 1.0)

    df_d["flag_rec_stop"] = (df_d["is_recording"] == 0) | (df_d["is_stalled"] == 1)
    df_d["flag_hdd_real"] = (
        (df_d["has_writable_hdd"] == 0)
        | (df_d["hdd_err"] == 1)
        | (df_d["hdd_health_pct"] <= 70)
        | (df_d["bad_sectors"] > 0)
        | (df_d["hdd_temp_clean"] >= 55)
    )

    agg_dvr = (
        df_d.groupby(["gateway", "block_ts"], as_index=False)
        .agg(
            site=("site", lambda x: x.mode().iloc[0] if len(x.mode()) > 0 else x.iloc[0]),
            type=("type", "first"),
            is_white=("is_white", "first"),
            n_logs=("ts", "count"),
            nvr_down_rate=("flag_nvr_down", "mean"),
            hdd_bad_rate=("flag_hdd_real", "mean"),
            rec_stop_rate=("flag_rec_stop", "mean"),
            has_rec_fail_rate=("has_rec_fail", "mean"),
            hdd_health_min=("hdd_health_pct", "min"),
            hdd_temp_mean=("hdd_temp_clean", "mean"),
            hdd_temp_max=("hdd_temp_clean", "max"),
            bad_sectors_max=("bad_sectors", "max"),
            pending_sectors_max=("pending_sectors", "max"),
            read_errors_max=("read_errors", "max"),
            power_on_hours_max=("power_on_hours", "max"),
            cam_online_ratio_mean=("cam_online_ratio", "mean"),
            min_since_rec_max=("min_since_rec", "max"),
        )
    )

    gw = str(agg_dvr["gateway"].iloc[0])
    g = _align_gateway_grid(agg_dvr, gw, "n_logs")

    g["block_gangguan"] = (
        (g["nvr_down_rate"] >= 0.15)
        | (g["hdd_bad_rate"] >= 0.15)
    ).astype(int)
    g["hour_block"] = g.index.hour

    g["nvr_down_24h"] = g["nvr_down_rate"].rolling(4, min_periods=1).mean()
    g["nvr_down_48h"] = g["nvr_down_rate"].rolling(8, min_periods=1).mean()
    g["hdd_bad_24h"] = g["hdd_bad_rate"].rolling(4, min_periods=1).mean()
    g["rec_stop_24h"] = g["rec_stop_rate"].rolling(4, min_periods=1).mean()
    g["rec_stop_48h"] = g["rec_stop_rate"].rolling(8, min_periods=1).mean()
    g["has_rec_fail_24h"] = g["has_rec_fail_rate"].rolling(4, min_periods=1).mean()

    g["hdd_temp_mean_24h"] = g["hdd_temp_mean"].rolling(4, min_periods=1).mean()
    g["hdd_temp_slope_48h"] = g["hdd_temp_mean"] - g["hdd_temp_mean"].shift(8)
    g["hdd_health_drop_48h"] = g["hdd_health_min"].shift(8) - g["hdd_health_min"]
    g["bad_sectors_delta_48h"] = g["bad_sectors_max"] - g["bad_sectors_max"].shift(8)
    g["read_errors_delta_48h"] = g["read_errors_max"] - g["read_errors_max"].shift(8)

    g["cam_ratio_24h"] = g["cam_online_ratio_mean"].rolling(4, min_periods=1).mean()
    g["missing_count_48h"] = g["is_missing_block"].rolling(8, min_periods=1).sum()
    g["gangguan_count_48h"] = g["block_gangguan"].rolling(8, min_periods=1).sum()

    latest_feat_row = g.iloc[-1]
    latest_raw = df_d.iloc[-1]
    is_offline = bool(latest_raw["nvr_conn"] == 0) if pd.notna(latest_raw["nvr_conn"]) else False

    metrics = {
        "nvr_status": "Offline" if is_offline else "Online",
        "hdd_health_pct": None if is_offline or pd.isna(latest_raw["hdd_health_pct"]) else int(latest_raw["hdd_health_pct"]),
        "hdd_temp_c": None if is_offline or pd.isna(latest_raw["hdd_temp_clean"]) else round(float(latest_raw["hdd_temp_clean"]), 1),
        "bad_sector_count": None if is_offline or pd.isna(latest_raw["bad_sectors"]) else int(latest_raw["bad_sectors"]),
        "nvr_down_ratio": round(float(latest_feat_row["nvr_down_rate"]), 2) if pd.notna(latest_feat_row["nvr_down_rate"]) else 0.0,
        "active_cameras": int(latest_raw["cam_online"]) if pd.notna(latest_raw["cam_online"]) else (0 if is_offline else 2),
        "max_cameras": int(latest_raw["cam_total"]) if pd.notna(latest_raw["cam_total"]) else 2,
        "recording_failed": bool(latest_raw["has_rec_fail"] == 1 or latest_raw["is_recording"] == 0) if pd.notna(latest_raw["is_recording"]) else is_offline,
    }
    return _row_to_feature_dict(latest_feat_row, feature_cols), metrics
