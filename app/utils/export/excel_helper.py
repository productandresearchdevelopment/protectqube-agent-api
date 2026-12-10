import io
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

WIB = timezone(timedelta(hours=7))

# ─── Color Palette & Styles ──────────────────────────────────────────────────
# Modern Dark Navy & Slate matching ProtectQube reference pattern
COLOR_HEADER_BG = "1E293B"       # Dark Navy (Tier 1 Header)
COLOR_SUBHEADER_BG = "334155"    # Slate Navy (Tier 2 Sub-header)
COLOR_HEADER_TEXT = "FFFFFF"     # White
COLOR_ZEBRA_ROW = "F8FAFC"       # Light Slate
COLOR_BORDER = "CBD5E1"          # Thin border gray
COLOR_KPI_BG = "F1F5F9"          # Light KPI card background
COLOR_SUCCESS_TEXT = "047857"    # Emerald
COLOR_DANGER_TEXT = "B91C1C"     # Rose
COLOR_WARNING_TEXT = "B45309"    # Amber

FONT_FAMILY = "Segoe UI"

BORDER_THIN = Border(
    left=Side(style="thin", color=COLOR_BORDER),
    right=Side(style="thin", color=COLOR_BORDER),
    top=Side(style="thin", color=COLOR_BORDER),
    bottom=Side(style="thin", color=COLOR_BORDER),
)

HEADER_FILL = PatternFill(start_color=COLOR_HEADER_BG, end_color=COLOR_HEADER_BG, fill_type="solid")
SUBHEADER_FILL = PatternFill(start_color=COLOR_SUBHEADER_BG, end_color=COLOR_SUBHEADER_BG, fill_type="solid")
ZEBRA_FILL = PatternFill(start_color=COLOR_ZEBRA_ROW, end_color=COLOR_ZEBRA_ROW, fill_type="solid")
KPI_FILL = PatternFill(start_color=COLOR_KPI_BG, end_color=COLOR_KPI_BG, fill_type="solid")

HEADER_FONT = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_HEADER_TEXT)
SUBHEADER_FONT = Font(name=FONT_FAMILY, size=9, bold=True, color="FFFFFF")
DATA_FONT = Font(name=FONT_FAMILY, size=10, color="0F172A")
TITLE_FONT = Font(name=FONT_FAMILY, size=14, bold=True, color="0F172A")
SUBTITLE_FONT = Font(name=FONT_FAMILY, size=9, italic=True, color="64748B")
KPI_LABEL_FONT = Font(name=FONT_FAMILY, size=8, bold=True, color="64748B")
KPI_VAL_FONT = Font(name=FONT_FAMILY, size=12, bold=True, color="0F172A")


def _apply_title_block(
    ws,
    title: str,
    date_range: Optional[str] = None,
    total_records: int = 0,
    kpis: Optional[List[tuple]] = None,
    include_brand: bool = True,
) -> int:
    """Writes corporate header block, generation timestamp, and optional KPI tiles."""
    now_wib = datetime.now(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")

    if include_brand:
        # Title
        ws["A1"] = "PROTECTQUBE AIOPS"
        ws["A1"].font = Font(name=FONT_FAMILY, size=9, bold=True, color="0073EA")

        ws["A2"] = title
        ws["A2"].font = TITLE_FONT

        period_str = date_range if date_range else "Current Period"
        ws["A3"] = f"Monitored Period: {period_str}  |  Generated on: {now_wib}  |  Total Records: {total_records}"
        ws["A3"].font = SUBTITLE_FONT

        current_row = 5
    else:
        # Title without PROTECTQUBE AIOPS
        ws["A1"] = title
        ws["A1"].font = TITLE_FONT

        period_str = date_range if date_range else "Current Period"
        ws["A2"] = f"Monitored Period: {period_str}  |  Generated on: {now_wib}  |  Total Records: {total_records}"
        ws["A2"].font = SUBTITLE_FONT

        current_row = 4

    # Optional KPI tiles row
    if kpis:
        col_start = 1
        for label, val in kpis:
            col_letter = get_column_letter(col_start)
            next_col_letter = get_column_letter(col_start + 1)

            cell_label = ws[f"{col_letter}{current_row}"]
            cell_label.value = label.upper()
            cell_label.font = KPI_LABEL_FONT
            cell_label.alignment = Alignment(horizontal="center")
            cell_label.fill = KPI_FILL
            cell_label.border = BORDER_THIN
            ws.merge_cells(f"{col_letter}{current_row}:{next_col_letter}{current_row}")

            cell_val = ws[f"{col_letter}{current_row + 1}"]
            cell_val.value = val
            cell_val.font = KPI_VAL_FONT
            cell_val.alignment = Alignment(horizontal="center")
            cell_val.fill = KPI_FILL
            cell_val.border = BORDER_THIN
            ws.merge_cells(f"{col_letter}{current_row + 1}:{next_col_letter}{current_row + 1}")

            col_start += 2

        current_row += 3
    else:
        current_row = current_row + 1

    return current_row


def _merge_and_style_header_block(
    ws,
    start_row: int,
    start_col: int,
    end_row: int,
    end_col: int,
    title: str,
    fill=HEADER_FILL,
    font=HEADER_FONT,
    alignment=None,
):
    """Styles a 2-tier merged rectangular header area ensuring all cells receive borders and fills."""
    if alignment is None:
        alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for r in range(start_row, end_row + 1):
        for c in range(start_col, end_col + 1):
            cell = ws.cell(row=r, column=c)
            cell.fill = fill
            cell.border = BORDER_THIN
            cell.font = font
            cell.alignment = alignment

    ws.cell(row=start_row, column=start_col, value=title)
    if start_row != end_row or start_col != end_col:
        ws.merge_cells(start_row=start_row, start_column=start_col, end_row=end_row, end_column=end_col)


def _autofit_columns(ws, min_width=12, max_width=45, header_start_row=5):
    """Auto-adjusts column widths to content + non-merged header cells with safety margins."""
    merged_multi_col = set()
    for rng in ws.merged_cells.ranges:
        if rng.min_col != rng.max_col:
            for r in range(rng.min_row, rng.max_row + 1):
                for c in range(rng.min_col, rng.max_col + 1):
                    merged_multi_col.add((r, c))

    for col in ws.columns:
        max_len = 0
        col_idx = col[0].column
        col_letter = get_column_letter(col_idx)
        for cell in col:
            if cell.row < header_start_row:
                continue
            if (cell.row, col_idx) in merged_multi_col:
                continue
            if cell.value is not None:
                s = str(cell.value)
                max_len = max(max_len, len(s))

        calc_width = max(min_width, min(max_len + 4, max_width))
        ws.column_dimensions[col_letter].width = calc_width


# ─── 1. DVR Report Excel Builder (2-Tier Header with Merged Groups) ───────────

def build_dvr_report_excel(
    gateways: List[Dict[str, Any]],
    summary: Optional[Dict[str, Any]] = None,
    date_range: Optional[str] = None,
) -> io.BytesIO:
    """
    Builds a formatted Excel workbook for DVR & Recording Report matching the UI:
    - 2-Tier grouped headers (without DVR Storage — shown in Device Detail & PDF):
      No., Location, Client, Type, CPU – DVR Communication (Uptime, Downtime, SR),
      Camera Status (Total, Online, Loss, SR), Recording Status (Record, Not Record, SR), UPTIME (%)
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "DVR Report"
    ws.views.sheetView[0].showGridLines = True

    kpis = []
    if summary:
        kpis = [
            ("Total Gateway", summary.get("total_gateways", len(gateways))),
            ("SLA Reached (>=98%)", f"{summary.get('sla_tercapai', 0)} ({summary.get('sla_tercapai_percent', 0)}%)"),
            ("Warning (85-98%)", f"{summary.get('sla_warning', 0)} ({summary.get('sla_warning_percent', 0)}%)"),
            ("Breached (<85%)", f"{summary.get('sla_critical', 0)} ({summary.get('sla_critical_percent', 0)}%)"),
        ]

    start_row = _apply_title_block(
        ws,
        title="REPORT DVR & RECORDING",
        date_range=date_range,
        total_records=len(gateways),
        kpis=kpis,
        include_brand=False,
    )

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18

    r1 = start_row
    r2 = start_row + 1

    ws.row_dimensions[r1].height = 26
    ws.row_dimensions[r2].height = 24

    # 1. Tier 1 Headers (matches Report DVR UI table — DVR Storage hidden)
    _merge_and_style_header_block(ws, r1, 1, r2, 1, "No.")
    _merge_and_style_header_block(ws, r1, 2, r2, 2, "Location")
    _merge_and_style_header_block(ws, r1, 3, r2, 3, "Client")
    _merge_and_style_header_block(ws, r1, 4, r2, 4, "Type")
    _merge_and_style_header_block(ws, r1, 5, r1, 7, "CPU – DVR Communication")
    _merge_and_style_header_block(ws, r1, 8, r1, 10, "Recording Status")
    _merge_and_style_header_block(ws, r1, 11, r1, 14, "Camera Status")
    _merge_and_style_header_block(ws, r1, 15, r2, 15, "UPTIME (%)")

    # 2. Tier 2 Sub-headers
    sub_headers = {
        5: "Uptime",
        6: "Downtime",
        7: "Success Rate (%)",
        8: "Record",
        9: "Not Record",
        10: "Success Rate (%)",
        11: "Total",
        12: "Online",
        13: "Loss",
        14: "Success Rate (%)",
    }
    for col_idx, text in sub_headers.items():
        _merge_and_style_header_block(
            ws, r2, col_idx, r2, col_idx, text, fill=SUBHEADER_FILL, font=SUBHEADER_FONT
        )

    ws.freeze_panes = f"A{r2 + 1}"

    # 3. Data Rows
    curr_row = r2 + 1
    for idx, gw in enumerate(gateways, 1):
        ws.row_dimensions[curr_row].height = 20
        is_even = (idx % 2 == 0)
        row_fill = ZEBRA_FILL if is_even else None

        raw_type = str(gw.get("type") or "-")
        if "hitam" in raw_type.lower():
            type_label = "SmartBox Black"
        elif "putih" in raw_type.lower():
            type_label = "SmartBox White"
        else:
            type_label = raw_type

        is_not_installed = gw.get("has_dvr") is False or gw.get("dvr_model") == "Not Installed"
        if is_not_installed:
            row_values = [
                idx,
                gw.get("location") or gw.get("id") or "-",
                gw.get("customer") or "-",
                type_label,
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
                "-",
            ]
        else:
            cam_tot = gw.get("kamera_total", 0)
            cam_on = gw.get("kamera_online", 0)
            cam_loss = gw.get("kamera_offline") if gw.get("kamera_offline") is not None else max(0, cam_tot - cam_on)
            cam_sr = round((cam_on / max(1, cam_tot)) * 100.0, 1) if cam_tot > 0 else 100.0

            cpu_sr = gw.get("cpu_dvr_success_rate")
            rec_sr = gw.get("rec_success_rate")
            sla_val = gw.get("sla")
            if sla_val is None and cpu_sr is not None and rec_sr is not None:
                sla_val = round((float(cpu_sr) + cam_sr + float(rec_sr)) / 3.0, 1)

            row_values = [
                idx,
                gw.get("location") or gw.get("id") or "-",
                gw.get("customer") or "-",
                type_label,
                gw.get("cpu_dvr_uptime") or "-",
                gw.get("cpu_dvr_offline") or "0m",
                f"{cpu_sr}%" if cpu_sr is not None else "-",
                gw.get("rec_uptime") or "-",
                gw.get("rec_tidak_merekam") or "0m",
                f"{rec_sr}%" if rec_sr is not None else "-",
                cam_tot,
                cam_on,
                cam_loss,
                f"{cam_sr}%",
                f"{sla_val}%" if sla_val is not None else "-",
            ]

        for col_idx, val in enumerate(row_values, 1):
            cell = ws.cell(row=curr_row, column=col_idx, value=val)
            cell.font = DATA_FONT
            cell.border = BORDER_THIN
            if row_fill:
                cell.fill = row_fill

            if col_idx in [1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

            if col_idx in [5, 8, 12]:
                if str(val) != "-":
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
            elif col_idx in [6, 9, 13]:
                if str(val) not in ["0m", "0", "0h", "0.0", "-"]:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
            elif col_idx == 15 and str(val) != "-":
                try:
                    num_sla = float(str(val).replace("%", ""))
                    if num_sla >= 98.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
                    elif num_sla >= 85.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_WARNING_TEXT)
                    else:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
                except Exception:
                    pass

        curr_row += 1

    _autofit_columns(ws)
    min_col_widths = {
        "A": 6,
        "B": 34,
        "C": 14,
        "D": 18,
        "E": 14,
        "F": 14,
        "G": 20,
        "H": 14,
        "I": 14,
        "J": 20,
        "K": 10,
        "L": 10,
        "M": 10,
        "N": 20,
        "O": 15,
    }
    for col_l, min_w in min_col_widths.items():
        cur_w = ws.column_dimensions[col_l].width or 0
        ws.column_dimensions[col_l].width = max(cur_w, min_w)
    ws.column_dimensions["A"].width = 6

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def build_cellular_report_excel(
    gateways: List[Dict[str, Any]],
    summary: Optional[Dict[str, Any]] = None,
    date_range: Optional[str] = None,
) -> io.BytesIO:
    """
    Builds a formatted Excel workbook for Cellular Report matching the UI:
    - 2-Tier grouped headers: No., Location, Client, Type, Modem Device (Avg Temp),
      CPU – Modem Communication (Uptime, Downtime, Success Rate),
      Network Connection (Uptime, Downtime, Success Rate, Avg RSRP), UPTIME (%)
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cellular Report"
    ws.views.sheetView[0].showGridLines = True

    kpis = []
    if summary:
        kpis = [
            ("Total Gateway", summary.get("total_gateways", len(gateways))),
            ("SLA Reached (>=98%)", f"{summary.get('sla_tercapai', 0)} ({summary.get('sla_tercapai_percent', 0)}%)"),
            ("Warning (85-98%)", f"{summary.get('sla_warning', 0)} ({summary.get('sla_warning_percent', 0)}%)"),
            ("Breached (<85%)", f"{summary.get('sla_critical', 0)} ({summary.get('sla_critical_percent', 0)}%)"),
        ]

    start_row = _apply_title_block(
        ws,
        title="REPORT CELLULAR",
        date_range=date_range,
        total_records=len(gateways),
        kpis=kpis,
        include_brand=False,
    )

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18

    r1 = start_row
    r2 = start_row + 1

    ws.row_dimensions[r1].height = 26
    ws.row_dimensions[r2].height = 24

    # 1. Tier 1 Headers (matches Report Cellular UI table — SIM Card & Data hidden)
    _merge_and_style_header_block(ws, r1, 1, r2, 1, "No.")
    _merge_and_style_header_block(ws, r1, 2, r2, 2, "Location")
    _merge_and_style_header_block(ws, r1, 3, r2, 3, "Client")
    _merge_and_style_header_block(ws, r1, 4, r2, 4, "Type")
    _merge_and_style_header_block(ws, r1, 5, r1, 5, "Modem Device")
    _merge_and_style_header_block(ws, r1, 6, r1, 8, "CPU – Modem Communication")
    _merge_and_style_header_block(ws, r1, 9, r1, 12, "Cellular Connection")
    _merge_and_style_header_block(ws, r1, 13, r2, 13, "UPTIME (%)")

    # 2. Tier 2 Sub-headers
    sub_headers = {
        5: "Avg Temp (°C)",
        6: "Uptime",
        7: "Downtime",
        8: "Success Rate (%)",
        9: "Uptime",
        10: "Downtime",
        11: "Success Rate (%)",
        12: "Avg RSRP (dBm)",
    }
    for col_idx, text in sub_headers.items():
        _merge_and_style_header_block(
            ws, r2, col_idx, r2, col_idx, text, fill=SUBHEADER_FILL, font=SUBHEADER_FONT
        )

    # Lock headers while scrolling
    ws.freeze_panes = f"A{r2 + 1}"

    # 3. Data Rows
    curr_row = r2 + 1
    for idx, gw in enumerate(gateways, 1):
        ws.row_dimensions[curr_row].height = 20
        is_even = (idx % 2 == 0)
        row_fill = ZEBRA_FILL if is_even else None

        raw_type = str(gw.get("type") or "-")
        if "hitam" in raw_type.lower():
            type_label = "SmartBox Black"
        elif "putih" in raw_type.lower():
            type_label = "SmartBox White"
        else:
            type_label = raw_type

        temp_val = gw.get("modem_temp") if gw.get("modem_temp") is not None else gw.get("network_avg_temp")
        temp_str = f"{temp_val}°C" if temp_val is not None else "-"

        cpu_sr = gw.get("cpu_modem_success_rate")
        cpu_sr_str = f"{cpu_sr}%" if cpu_sr is not None else "-"

        net_sr = gw.get("network_success_rate")
        net_sr_str = f"{net_sr}%" if net_sr is not None else "-"

        rsrp_val = gw.get("network_avg_rsrp")
        rsrp_str = f"{rsrp_val} dBm" if rsrp_val is not None and rsrp_val != 0 else "-"

        sla_val = gw.get("sla")
        if sla_val is None and cpu_sr is not None and net_sr is not None:
            sla_val = round((float(cpu_sr) + float(net_sr)) / 2.0, 1)
        sla_str = f"{sla_val}%" if sla_val is not None else "-"

        row_values = [
            idx,
            gw.get("location") or gw.get("id") or "-",
            gw.get("customer") or "-",
            type_label,
            temp_str,
            gw.get("cpu_modem_uptime") or "-",
            gw.get("cpu_modem_offline") or "-",
            cpu_sr_str,
            gw.get("network_uptime") or "-",
            gw.get("network_offline") or "-",
            net_sr_str,
            rsrp_str,
            sla_str,
        ]

        for col_idx, val in enumerate(row_values, 1):
            cell = ws.cell(row=curr_row, column=col_idx, value=val)
            cell.font = DATA_FONT
            cell.border = BORDER_THIN
            if row_fill:
                cell.fill = row_fill

            if col_idx in [1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

            if col_idx in [6, 9]:
                if str(val) != "-":
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
            elif col_idx in [7, 10]:
                if str(val) not in ["0m", "0", "0h", "-"]:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
            elif col_idx == 13 and str(val) != "-":
                try:
                    num_sla = float(str(val).replace("%", ""))
                    if num_sla >= 98.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
                    elif num_sla >= 85.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_WARNING_TEXT)
                    else:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
                except Exception:
                    pass

        curr_row += 1

    _autofit_columns(ws)
    # Enforce generous minimum widths so 2-tier headers never wrap or clip
    min_col_widths = {
        "A": 6,
        "B": 34,
        "C": 14,
        "D": 17,
        "E": 18,
        "F": 14,
        "G": 14,
        "H": 18,
        "I": 14,
        "J": 14,
        "K": 18,
        "L": 18,
        "M": 15,
    }
    for col_l, min_w in min_col_widths.items():
        cur_w = ws.column_dimensions[col_l].width or 0
        ws.column_dimensions[col_l].width = max(cur_w, min_w)
    ws.column_dimensions["A"].width = 6

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def build_health_report_excel(
    gateways: List[Dict[str, Any]],
    summary: Optional[Dict[str, Any]] = None,
    date_range: Optional[str] = None,
) -> io.BytesIO:
    """
    Builds a formatted Excel workbook for System Health Report matching the UI:
    - 2-Tier grouped headers: Location, Type, CPU (Avg, Max, >80%), RAM (Avg, Max, >80%),
      Storage Usage (Avg, Max, >90%), Storage Health (Status, Life %),
      System Temperature (Avg, Peak), Uptime SLA (Duration, SLA %)
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "System Health Report"
    ws.views.sheetView[0].showGridLines = True

    kpis = []
    if summary:
        kpis = [
            ("Total Devices", summary.get("total_gateways", len(gateways))),
            ("Normal Health", f"{summary.get('normal', 0)} ({summary.get('normal_percent', 0)}%)"),
            ("Warning / Caution", f"{summary.get('warning', 0)} ({summary.get('warning_percent', 0)}%)"),
            ("Critical Health", f"{summary.get('critical', 0)} ({summary.get('critical_percent', 0)}%)"),
        ]

    start_row = _apply_title_block(
        ws,
        title="REPORT SYSTEM HEALTH",
        date_range=date_range,
        total_records=len(gateways),
        kpis=kpis,
        include_brand=False,
    )

    r1 = start_row
    r2 = start_row + 1

    ws.row_dimensions[r1].height = 24
    ws.row_dimensions[r2].height = 20

    # 1. Tier 1 Headers (12 columns matching simplified Main Table UI)
    _merge_and_style_header_block(ws, r1, 1, r2, 1, "No.")
    _merge_and_style_header_block(ws, r1, 2, r2, 2, "Location")
    _merge_and_style_header_block(ws, r1, 3, r2, 3, "Client")
    _merge_and_style_header_block(ws, r1, 4, r2, 4, "Type")
    _merge_and_style_header_block(ws, r1, 5, r2, 5, "Avg RAM (%)")
    _merge_and_style_header_block(ws, r1, 6, r1, 7, "CPU")
    _merge_and_style_header_block(ws, r1, 8, r1, 9, "Storage")
    _merge_and_style_header_block(ws, r1, 10, r1, 11, "Device")
    _merge_and_style_header_block(ws, r1, 12, r2, 12, "UPTIME")

    # 2. Tier 2 Sub-headers
    sub_headers = {
        6: "Avg Usage (%)",
        7: "Avg Temp (°C)",
        8: "Avg Usage (%)",
        9: "Health",
        10: "Uptime",
        11: "Downtime",
    }
    for col_idx, text in sub_headers.items():
        _merge_and_style_header_block(
            ws, r2, col_idx, r2, col_idx, text, fill=SUBHEADER_FILL, font=SUBHEADER_FONT
        )

    # 3. Data Rows
    curr_row = r2 + 1
    for idx, gw in enumerate(gateways, 1):
        ws.row_dimensions[curr_row].height = 20
        is_even = (idx % 2 == 0)
        row_fill = ZEBRA_FILL if is_even else None

        sla_val = gw.get("sla")
        if sla_val is None:
            sla_val = gw.get("uptime_pct", 100.0)
        sla_val = round(float(sla_val), 1)

        sd_life = gw.get("sd_life_pct", 100)
        sd_st = gw.get("sd_health_status", "Good")

        row_values = [
            idx,
            gw.get("location") or gw.get("id"),
            gw.get("customer", "-"),
            gw.get("type", "SmartBox Putih"),
            f"{gw.get('ram_avg', 0)}%",
            f"{gw.get('cpu_avg', 0)}%",
            f"{gw.get('temp_avg', 0)}°C",
            f"{gw.get('sd_avg', 0)}%",
            f"{sd_life}% ({sd_st})",
            gw.get("uptime_duration", "0m"),
            gw.get("downtime_duration", "0m"),
            f"{sla_val}%",
        ]

        for col_idx, val in enumerate(row_values, 1):
            cell = ws.cell(row=curr_row, column=col_idx, value=val)
            cell.font = DATA_FONT
            cell.border = BORDER_THIN
            if row_fill:
                cell.fill = row_fill

            if col_idx == 2:
                cell.alignment = Alignment(horizontal="left", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="center", vertical="center")

            if col_idx == 11:
                down_str = str(val or "0m").strip()
                if down_str not in ["0m", "0s", "0h 00m", "-"]:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
            elif col_idx == 12:
                try:
                    num_sla = float(str(val).replace("%", ""))
                    if num_sla >= 98.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
                    elif num_sla >= 95.0:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_WARNING_TEXT)
                    else:
                        cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
                except Exception:
                    pass

        curr_row += 1

    _autofit_columns(ws)
    ws.column_dimensions["A"].width = 6

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream


def build_cellular_dashboard_excel(
    gateways: List[Dict[str, Any]],
    summary: Optional[Dict[str, Any]] = None,
    filter_info: Optional[str] = None,
) -> io.BytesIO:
    """
    Builds a formatted Excel workbook for Fleet Cellular Connectivity Dashboard matching the UI table:
    - Headers: No., Gateway ID, Location, Client, Type, Modem, Provider, SIM Status, CPU - Modem, Status, Signal (RSRP), Signal Status, Last Telemetry Update
    - Offline Gateways: Retains last known good telemetry (modem model, SIM provider, SIM status, RSRP, and signal quality).
    """
    import re

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cellular Fleet"
    ws.views.sheetView[0].showGridLines = True

    kpis = []
    if summary:
        hitam = summary.get("smartbox_hitam", {})
        putih = summary.get("smartbox_putih", {})
        total_gw = summary.get("total_gateways", len(gateways))
        online_gw = summary.get("online", 0)
        offline_gw = summary.get("offline", 0)
        online_pct = summary.get("online_percent", 0.0)
        offline_pct = summary.get("offline_percent", 0.0)
        kpis = [
            ("Total Gateway", total_gw),
            ("Online", f"{online_gw} ({online_pct}%)"),
            ("Offline", f"{offline_gw} ({offline_pct}%)"),
            ("SmartBox Hitam", f"{hitam.get('total', 0)} ({hitam.get('online', 0)} Online)"),
            ("SmartBox Putih", f"{putih.get('total', 0)} ({putih.get('online', 0)} Online)"),
        ]

    start_row = _apply_title_block(
        ws,
        title="FLEET CELLULAR CONNECTIVITY",
        date_range=filter_info or "Real-time Telemetry Snapshot",
        total_records=len(gateways),
        kpis=kpis,
        include_brand=False,
    )

    r1 = start_row
    ws.row_dimensions[r1].height = 26

    headers = [
        "No.",
        "Gateway ID",
        "Location",
        "Client",
        "Type",
        "Modem",
        "Provider",
        "SIM Status",
        "CPU – Modem",
        "Status",
        "Signal (RSRP)",
        "Signal Status",
        "Uptime",
        "Incident History",
        "Last Telemetry Update",
    ]

    for col_idx, text in enumerate(headers, 1):
        cell = ws.cell(row=r1, column=col_idx, value=text)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.border = BORDER_THIN
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    curr_row = r1 + 1
    for idx, gw in enumerate(gateways, 1):
        ws.row_dimensions[curr_row].height = 20
        is_even = (idx % 2 == 0)
        row_fill = ZEBRA_FILL if is_even else None

        st = str(gw.get("status", "Online")).strip()
        is_off = (st.lower() == "offline")

        # Modem: preserve last known modem model
        raw_modem = str(gw.get("modem") or "").strip()
        if not raw_modem or raw_modem == "-" or "not detected" in raw_modem.lower() or "tidak" in raw_modem.lower():
            modem_display = "Not Detected"
        else:
            modem_display = raw_modem

        # Provider: preserve last known provider
        raw_prov = str(gw.get("provider") or "").strip()
        if not raw_prov or raw_prov in ["-", "No SIM", "N/A"]:
            prov_display = "No SIM"
        else:
            prov_display = raw_prov

        # SIM Status: preserve last known status
        raw_sim = str(gw.get("sim_status") or "").strip()
        if gw.get("is_quota_empty"):
            sim_display = "No Quota"
        elif any(k in raw_sim.lower() for k in ["ready", "aktif", "active", "inserted"]):
            sim_display = "Ready"
        elif raw_sim and raw_sim != "-":
            sim_display = raw_sim
        else:
            sim_display = "Not Detected"

        # CPU - Modem:
        cpu_modem = str(gw.get("cpu_modem") or ("No Response" if is_off else "Connected"))

        # Signal RSRP & Quality:
        rsrp_val = str(gw.get("signal_rsrp") or "-").strip()
        if rsrp_val and rsrp_val != "-":
            m = re.search(r"-?\d+", rsrp_val)
            num_rsrp = int(m.group(0)) if m else -99
            rsrp_display = f"{num_rsrp} dBm"
            if num_rsrp >= -70:
                sig_quality = "Excellent"
            elif num_rsrp >= -85:
                sig_quality = "Good"
            elif num_rsrp >= -100:
                sig_quality = "Fair"
            else:
                sig_quality = "Poor"
        else:
            rsrp_display = "-"
            sig_quality = "No Signal"

        if is_off:
            sig_status_display = f"{sig_quality} (Last Known)" if sig_quality != "No Signal" else "No Signal"
        else:
            if gw.get("is_quota_empty") or gw.get("data_status") == "No Internet":
                sig_status_display = "No Internet"
            else:
                sig_status_display = sig_quality

        uptime_display = str(gw.get("uptime") or "-").strip()
        if not uptime_display:
            uptime_display = "-"

        inc_count = gw.get("incident_count", gw.get("trouble_events_count", 0)) or 0
        inc_display = f"{inc_count} event{'s' if inc_count != 1 else ''}"

        row_values = [
            idx,
            gw.get("id", "-"),
            gw.get("location", "-"),
            gw.get("customer") or gw.get("client_name") or "-",
            gw.get("type", "-"),
            modem_display,
            prov_display,
            sim_display,
            cpu_modem,
            "Offline" if is_off else "Online",
            rsrp_display,
            sig_status_display,
            uptime_display,
            inc_display,
            gw.get("last_update", "-"),
        ]

        for col_idx, val in enumerate(row_values, 1):
            cell = ws.cell(row=curr_row, column=col_idx, value=val)
            cell.font = DATA_FONT
            cell.border = BORDER_THIN
            if row_fill:
                cell.fill = row_fill

            if col_idx in [1, 2, 4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15]:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

            # Status styling
            if col_idx == 10:
                if is_off:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
                else:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
            elif col_idx == 9:
                if "connected" in str(val).lower() and not is_off:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_SUCCESS_TEXT)
                else:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)
            elif col_idx == 14:
                if inc_count > 0:
                    cell.font = Font(name=FONT_FAMILY, size=10, bold=True, color=COLOR_DANGER_TEXT)

        curr_row += 1

    _autofit_columns(ws)
    ws.column_dimensions["A"].width = 6
    ws.column_dimensions["B"].width = 16

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return stream
