from typing import Dict, Any, List

def generate_recommendations(
    gateway_id: str,
    sys_pred: Dict[str, Any],
    cell_pred: Dict[str, Any],
    dvr_pred: Dict[str, Any],
    sys_metrics: Dict[str, Any],
    cell_metrics: Dict[str, Any],
    dvr_metrics: Dict[str, Any]
) -> List[Dict[str, str]]:
    recs = []

    if dvr_pred.get("severity") == "Critical":
        bad_sec = dvr_metrics.get("bad_sector_count", 0) or 0
        hdd_health = dvr_metrics.get("hdd_health_pct", 100) or 100
        hdd_temp = dvr_metrics.get("hdd_temp_c", 40) or 40
        nvr_down = dvr_metrics.get("nvr_down_ratio", 0) or 0

        if bad_sec > 0 or hdd_health <= 60:
            recs.append({
                "priority": "CRITICAL",
                "category": "DVR & Storage",
                "action": "Segera Ganti HDD Surveillance & Backup Arsip",
                "detail": f"Terdeteksi {bad_sec} bad sector dengan sisa kesehatan HDD {hdd_health}%. Siapkan unit HDD baru (WD Purple / Seagate SkyHawk) untuk penggantian on-site."
            })
        if hdd_temp >= 54:
            recs.append({
                "priority": "WARNING",
                "category": "DVR Thermal",
                "action": "Periksa Ventilasi Casing NVR",
                "detail": f"Suhu HDD terpantau {hdd_temp}°C (ambang batas 55°C). Bersihkan debu kipas pendingin NVR."
            })
        if nvr_down >= 0.3 or not recs:
            recs.append({
                "priority": "CRITICAL",
                "category": "DVR Hardware",
                "action": "Inspeksi Koneksi Kabel LAN & Adaptor Daya NVR",
                "detail": f"Terdeteksi risiko koneksi NVR terputus atau fluktuasi link ke gateway. Periksa koneksi kabel LAN RJ45 dan adaptor daya 12V NVR."
            })
    elif dvr_pred.get("severity") == "Warning":
        recs.append({
            "priority": "WARNING",
            "category": "DVR & Recording",
            "action": "Monitoring Kestabilan Koneksi NVR & SMART HDD",
            "detail": "Karakteristik koneksi menunjukkan jitter link NVR. Lakukan pengecekan kabel LAN dan pantau kesehatan SMART berkala."
        })

    if cell_pred.get("severity") == "Critical":
        csq = cell_metrics.get("csq", 15) or 15
        loss = cell_metrics.get("packet_loss_pct", 0) or 0
        modem_down = cell_metrics.get("modem_down_ratio", 0) or 0
        reconnect = cell_metrics.get("reconnect_count_24h", 0) or 0

        if modem_down >= 0.3 or reconnect >= 15:
            recs.append({
                "priority": "CRITICAL",
                "category": "Cellular Hardware",
                "action": "Cek Koneksi Port USB Modem & Kestabilan Catu Daya",
                "detail": f"Modem mengalami down {int(modem_down*100)}% dengan {reconnect} kali reconnect dalam 24 jam. Periksa apakah port USB longgar atau terjadi brownout."
            })
        if csq <= 9 or loss >= 20:
            recs.append({
                "priority": "CRITICAL",
                "category": "Cellular Signal",
                "action": "Reposisi / Ganti Antena Eksternal & Cek Kartu SIM",
                "detail": f"Kualitas sinyal CSQ rendah ({csq}/31) dengan packet loss {loss}%. Pasang antena omni high-gain atau pindahkan antena ke luar enclosure logam."
            })
        if not any(r.get("category", "").startswith("Cellular") for r in recs):
            recs.append({
                "priority": "CRITICAL",
                "category": "Cellular",
                "action": "Cek Kestabilan Sinyal 4G, Antena Eksternal & Kartu SIM",
                "detail": "Model mendeteksi risiko tinggi kegagalan koneksi seluler dalam 24-48 jam ke depan."
            })
    elif cell_pred.get("severity") == "Warning":
        recs.append({
            "priority": "WARNING",
            "category": "Cellular",
            "action": "Monitoring Fluktuasi Sinyal Seluler",
            "detail": "Sinyal menunjukkan pola jitter berkala. Hubungi provider IoT jika latensi tidak membaik."
        })

    if sys_pred.get("severity") == "Critical":
        cpu_temp = sys_metrics.get("cpu_temp_c", 50) or 50
        uv = sys_metrics.get("undervoltage_now", False)
        uv_count = sys_metrics.get("undervoltage_count_24h", 0) or 0

        if cpu_temp >= 80:
            recs.append({
                "priority": "CRITICAL",
                "category": "System Thermal",
                "action": "Matikan / Dinginkan Gateway Segera (Thermal Throttling)",
                "detail": f"Suhu CPU melampaui batas kritis ({cpu_temp}°C >= 80°C). Periksa kipas panel pendingin dan sirkulasi ruangan lokasi gateway."
            })
        if uv or uv_count >= 5:
            recs.append({
                "priority": "CRITICAL",
                "category": "Power Supply",
                "action": "Ganti Adaptor Daya 12V & Pasang Stabilizer/UPS",
                "detail": f"Terdeteksi insiden undervoltage ({uv_count}x dalam 24 jam). Tegangan input drop berpotensi menyebabkan file-system korup."
            })
        if not any(r.get("category", "").startswith(("System", "Power")) for r in recs):
            recs.append({
                "priority": "CRITICAL",
                "category": "Power Supply",
                "action": "Periksa Stabilitas Adaptor Daya 12V & Sirkulasi Enclosure Gateway",
                "detail": "Model mendeteksi risiko tinggi gangguan kestabilan daya atau thermal sistem gateway dalam 72-96 jam."
            })
    elif sys_pred.get("severity") == "Warning":
        recs.append({
            "priority": "WARNING",
            "category": "System Health",
            "action": "Pembersihan Rutin Enclosure & Monitor Suhu",
            "detail": "Beban CPU/Suhu berada pada batas atas nominal. Cek ventilasi filter udara."
        })

    if not recs:
        recs.append({
            "priority": "NORMAL",
            "category": "Fleet Operations",
            "action": "Operasional Normal — Tidak Ada Tindakan Diperlukan",
            "detail": "Seluruh parameter hardware, sinyal seluler, dan perekam DVR beroperasi dalam toleransi optimal."
        })

    return recs
