import re
import logging
from typing import Optional
from fastapi import APIRouter, Depends, Query, Response, HTTPException

logger = logging.getLogger(__name__)
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.agents.agent_manager import agent_manager
from app.api.deps import get_current_user
from app.models.base_models import User
from app.services.system_health_service import system_health_service
from app.services.cellular_service import cellular_service
from app.services.incident_alert_service import incident_alert_service
from app.services.dvr_service import dvr_service
from app.services.cellular_report_service import cellular_report_service
from app.services.dvr_report_service import dvr_report_service
from app.services.health_report_service import health_report_service
from app.services.sla_report_service import sla_report_service
from app.services.analytics_service import analytics_service
from app.schemas.system_health import SystemHealthDashboardResponse, GatewayDetailResponse
from app.schemas.cellular import CellularDashboardResponse, CellularGatewayDetailResponse

from app.schemas.dvr import DVRDashboardResponse, DVRGatewayDetailResponse
from app.schemas.cellular_report import CellularReportResponse, CellularReportGatewayDetailResponse
from app.schemas.dvr_report import DVRReportResponse, DVRReportGatewayDetailResponse
from app.schemas.health_report import HealthReportResponse, HealthReportGatewayDetailResponse
from app.schemas.sla_report import SLAReportResponse, SLAReportGatewayDetailResponse

router = APIRouter(prefix="/monitoring", tags=["Monitoring & Diagnostics"])


@router.get("/health")
def get_gateway_health():
    """
    Returns latest full diagnostic snapshot for SmartBox Gateway:
    1. Connectivity Agent (Quectel Modem & SIM Card)
    2. DVR Health Agent (Storage, Recording & Channels)
    3. System Health Agent (CPU, RAM, SD Card)
    """
    snapshot = agent_manager.get_latest()
    return {
        "status": True,
        "data": snapshot,
    }


@router.post("/trigger")
def trigger_agent_inspection(current_user: User = Depends(get_current_user)):
    """
    Forces an immediate real-time inspection cycle across all 3 monitoring agents.
    """
    fresh_snapshot = agent_manager.collect_all()
    return {
        "status": True,
        "message": "Real-time diagnostic inspection completed",
        "data": fresh_snapshot,
    }


@router.get("/connectivity")
def get_connectivity_status():
    """
    Detailed Quectel Modem & SIM health.
    """
    return {
        "status": True,
        "data": agent_manager.connectivity_agent.inspect(),
    }


@router.get("/dvr")
def get_dvr_status():
    """
    Detailed DVR and CCTV status.
    """
    return {
        "status": True,
        "data": agent_manager.dvr_agent.inspect(),
    }


@router.get("/system")
def get_system_status():
    """
    Detailed SBC System Health (CPU, RAM, SD Card).
    """
    return {
        "status": True,
        "data": agent_manager.system_agent.inspect(),
    }


@router.get("/system-health-dashboard", response_model=SystemHealthDashboardResponse)
def get_system_health_dashboard(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    status: Optional[str] = Query(None, description="Filter status gateway"),
    client: Optional[str] = Query(None, description="Filter client / customer"),
    page: int = Query(1, ge=1, description="Nomor halaman"),
    page_size: int = Query(5, ge=1, le=100, description="Jumlah item per halaman"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_order: Optional[str] = Query(None, description="Arah sorting: asc atau desc"),
):
    """
    Fleet Dashboard Telemetry for System Health (2,000 SmartBoxes):
    - Summary metrics
    - Historical timeline charts
    - Filterable and paginated gateway list
    Delegates cleanly to SystemHealthService.
    """
    dashboard_data = system_health_service.get_full_dashboard(
        search=search,
        gateway_type=gateway_type,
        status=status,
        client=client,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return {
        "status": True,
        "data": dashboard_data,
    }


@router.get("/gateway/{gateway_id}/detail", response_model=GatewayDetailResponse)
def get_gateway_detail(gateway_id: str):
    """
    Detailed diagnostic snapshot for a specific gateway (for bottom detail panel).
    """
    detail = system_health_service.get_gateway_detail(gateway_id)
    return {
        "status": True,
        "data": detail,
    }


@router.get("/cellular-dashboard", response_model=CellularDashboardResponse)
def get_cellular_dashboard(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    status: Optional[str] = Query(None, description="Filter status gateway: Online, Degraded, Offline"),
    provider: Optional[str] = Query(None, description="Filter provider SIM card"),
    cpu_modem: Optional[str] = Query(None, description="Filter status komunikasi CPU-Modem: Connected, Not Connected, No Response"),
    client: Optional[str] = Query(None, description="Filter client / customer: BCA, DANAMON, etc."),
    page: int = Query(1, ge=1, description="Nomor halaman"),
    page_size: int = Query(5, ge=1, le=100, description="Jumlah item per halaman"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_order: Optional[str] = Query(None, description="Arah sorting: asc atau desc"),
):
    """
    Fleet Dashboard Telemetry for Cellular Connectivity (2,000 SmartBoxes):
    - Modem, SIM Card, Signal (RSRP), and Network status
    - CPU-Modem communication health breakdown
    - Filterable and paginated gateway list
    """
    dashboard_data = cellular_service.get_full_dashboard(
        search=search,
        gateway_type=gateway_type,
        status=status,
        provider=provider,
        cpu_modem=cpu_modem,
        client=client,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return {
        "status": True,
        "data": dashboard_data,
    }


@router.get("/cellular/export-excel")
@router.get("/cellular-dashboard/export-excel")
def export_cellular_dashboard_excel(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    status: Optional[str] = Query(None, description="Filter status gateway: Online, Degraded, Offline"),
    provider: Optional[str] = Query(None, description="Filter provider SIM card"),
    cpu_modem: Optional[str] = Query(None, description="Filter status komunikasi CPU-Modem"),
    client: Optional[str] = Query(None, description="Filter client / customer"),
):
    """
    Exports fleet cellular telemetry data matching dashboard table to professional Excel (.xlsx) file,
    retaining last known state for offline gateways.
    """
    try:
        excel_stream = cellular_service.export_excel(
            search=search,
            gateway_type=gateway_type,
            status=status,
            provider=provider,
            cpu_modem=cpu_modem,
            client=client,
        )
        from datetime import datetime
        date_str = datetime.now().strftime("%d%m%Y")
        filename = f"CELLULAR_TELEMETRY_{date_str}.xlsx"
        return Response(
            content=excel_stream.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting Cellular dashboard Excel: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate Excel export: {str(e)}")


@router.get("/cellular/gateway/{gateway_id}/detail", response_model=CellularGatewayDetailResponse)
def get_cellular_gateway_detail(gateway_id: str):
    """
    Detailed cellular connectivity telemetry for a specific gateway
    (CPU-Modem communication, Signal RSRP, Network & SIM details, Modem temperature).
    """
    detail_data = cellular_service.get_gateway_detail(gateway_id)
    return {
        "status": True,
        "data": detail_data,
    }


@router.get("/cellular/gateway/{gateway_id}/system-logs")
@router.get("/gateway/{gateway_id}/system-logs")
def get_gateway_system_logs(
    gateway_id: str,
    date: Optional[str] = Query(None, description="Tanggal log (format: YYYY-MM-DD, default hari ini)"),
    search: Optional[str] = Query(None, description="Pencarian kata kunci dalam log"),
    level: Optional[str] = Query(None, description="Filter log level (INFO, WARN, ERROR)"),
    download: bool = Query(False, description="Jika True, langsung unduh sebagai file .log / .txt"),
):
    """
    Mengambil data riil log sistem per menit dari telemetri MQTT untuk gateway tertentu pada tanggal yang dipilih.
    Mendukung filter tanggal harian, pencarian kata kunci, dan unduhan file mentah.
    """
    result = cellular_service.get_gateway_system_logs(
        gateway_id=gateway_id,
        date_str=date,
        search=search,
        level=level,
    )
    if download:
        safe_dev = re.sub(r"[^\w\s-]", "", result.get("gateway_id") or gateway_id).strip().replace(" ", "_")
        target_date = result.get("date") or "today"
        filename = f"SystemLog_{safe_dev}_{target_date}.log"
        content = result.get("raw_text") or "No system logs available for this date."
        return Response(
            content=content,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    return {
        "status": True,
        "data": result,
    }


@router.get("/dvr-dashboard", response_model=DVRDashboardResponse)
def get_dvr_dashboard(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    status: Optional[str] = Query(None, description="Filter status gateway/recording"),
    client: Optional[str] = Query(None, description="Filter client / customer"),
    page: int = Query(1, ge=1, description="Nomor halaman"),
    page_size: int = Query(5, ge=1, le=100, description="Jumlah item per halaman"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_order: Optional[str] = Query(None, description="Arah sorting: asc atau desc"),
):
    """
    Fleet Dashboard Telemetry for DVR & Recording (2,000 SmartBoxes):
    - DVR/NVR status, Camera channels (Online, No Video, Offline)
    - Recording status, Storage usage timeline, and CPU-DVR communication
    - Filterable and paginated gateway list
    """
    dashboard_data = dvr_service.get_dashboard(
        search=search,
        gateway_type=gateway_type,
        status=status,
        client=client,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return {
        "status": True,
        "data": dashboard_data,
    }


@router.get("/dvr/gateway/{gateway_id}/detail", response_model=DVRGatewayDetailResponse)
def get_dvr_gateway_detail(gateway_id: str):
    """
    Detailed telemetry for a specific gateway DVR and Camera recording preview.
    """
    detail_data = dvr_service.get_gateway_detail(gateway_id)
    return {
        "status": True,
        "data": detail_data,
    }


@router.post("/dvr/gateway/{gateway_id}/reboot")
def reboot_dvr_gateway(gateway_id: str):
    """
    Publishes MQTT command 'REBOOT_NVR' to topic pqube/nms/{gateway_id}/command
    """
    from fastapi import HTTPException
    res = dvr_service.reboot_gateway_nvr(gateway_id)
    if not res.get("success"):
        raise HTTPException(status_code=500, detail=res.get("message"))
    return {
        "status": True,
        "data": res,
    }


@router.get("/reports/cellular", response_model=CellularReportResponse)
def get_cellular_report(
    search: Optional[str] = Query(None, description="Cari Device ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    provider: Optional[str] = Query(None, description="Filter provider SIM card"),
    location: Optional[str] = Query(None, description="Filter lokasi/kota"),
    client: Optional[str] = Query(None, description="Filter client"),
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
    page: int = Query(1, ge=1, description="Nomor halaman"),
    page_size: int = Query(10, ge=1, le=100, description="Jumlah item per halaman"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_dir: Optional[str] = Query("desc", description="Arah sorting (asc/desc)"),
):
    """
    Historical Telemetry Report for Cellular Fleet (2,000 SmartBoxes):
    - Multi-metric historical SLAs: CPU-Modem communication, Network connection,
      RSRP, Modem Temperature, Trouble incident events.
    """
    report_data = cellular_report_service.get_report(
        search=search,
        gateway_type=gateway_type,
        provider=provider,
        location=location,
        client=client,
        date_range=date_range,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    return {
        "status": True,
        "data": report_data,
    }


@router.get("/reports/cellular/export")
@router.get("/reports/cellular/export-excel")
def export_cellular_report_excel(
    search: Optional[str] = Query(None, description="Cari Device ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    provider: Optional[str] = Query(None, description="Filter provider SIM card"),
    location: Optional[str] = Query(None, description="Filter lokasi/kota"),
    client: Optional[str] = Query(None, description="Filter client"),
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_dir: Optional[str] = Query(None, description="Arah sorting: asc | desc"),
):
    """
    Exports fleet cellular telemetry data to professional Excel (.xlsx) file.
    """
    try:
        excel_stream = cellular_report_service.export_excel(
            search=search,
            gateway_type=gateway_type,
            provider=provider,
            location=location,
            client=client,
            date_range=date_range,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        from datetime import datetime
        date_str = datetime.now().strftime("%d%m%Y")
        filename = f"CELLULAR_REPORT_{date_str}.xlsx"
        return Response(
            content=excel_stream.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting Cellular report Excel: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate Excel export: {str(e)}")


@router.get("/reports/cellular/gateway/{gateway_id}/export-pdf")
def export_cellular_detail_pdf(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
):
    """
    Exports detailed Cellular performance report to PDF (.pdf) format.
    """
    try:
        detail = cellular_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
        loc_clean = re.sub(r"[^\w\s-]", "", detail.get("location") or gateway_id).strip().replace(" ", "_")
        safe_range = (date_range or "current").replace(" ", "_").replace("/", "-")
        filename = f"Cellular_Detail_{loc_clean}_{safe_range}.pdf"
        pdf_stream = cellular_report_service.export_detail_pdf(gateway_id=gateway_id, date_range=date_range)
        return Response(
            content=pdf_stream.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting Cellular detail PDF: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF export: {str(e)}")


@router.get("/reports/cellular/gateway/{gateway_id}/detail", response_model=CellularReportGatewayDetailResponse)
def get_cellular_report_gateway_detail(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
):
    """
    Detailed performance telemetry for a specific gateway in Cellular Report.
    """
    detail_data = cellular_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
    return {
        "status": True,
        "data": detail_data,
    }


@router.get("/reports/cellular/gateway/{gateway_id}/incident-evidence")
def get_cellular_report_incident_evidence(
    gateway_id: str,
    start_time: str = Query(..., description="Incident start time (YYYY-MM-DD HH:MM:SS WIB)"),
    end_time: Optional[str] = Query(None, description="Incident end time (YYYY-MM-DD HH:MM:SS WIB)"),
):
    """
    Real telemetry snapshot & timestamped system logs around a specific cellular incident.
    """
    data = cellular_report_service.get_incident_evidence(
        gateway_id=gateway_id,
        start_time=start_time,
        end_time=end_time,
    )
    return {
        "status": True,
        "data": data,
    }


@router.get("/reports/dvr", response_model=DVRReportResponse)
def get_dvr_report(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    dvr_brand: Optional[str] = Query(None, description="Filter merek DVR/NVR"),
    location: Optional[str] = Query(None, description="Filter lokasi/kota"),
    client: Optional[str] = Query(None, description="Filter client"),
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
    page: int = Query(1, ge=1, description="Nomor halaman"),
    page_size: int = Query(10, ge=1, le=100, description="Jumlah item per halaman"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_dir: Optional[str] = Query(None, description="Arah sorting: asc | desc"),
):
    """
    Historical Telemetry Report for DVR Fleet (2,000 SmartBoxes):
    - Multi-metric historical SLAs: CPU-DVR communication, Camera Channels,
      Recording status, and trouble incident events (excluding generic Device Offline).
    """
    report_data = dvr_report_service.get_report(
        search=search,
        gateway_type=gateway_type,
        dvr_brand=dvr_brand,
        location=location,
        client=client,
        date_range=date_range,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_dir=sort_dir,
    )
    return {
        "status": True,
        "data": report_data,
    }


@router.get("/reports/dvr/export")
@router.get("/reports/dvr/export-excel")
def export_dvr_report_excel(
    search: Optional[str] = Query(None, description="Cari Gateway ID atau Lokasi"),
    gateway_type: Optional[str] = Query(None, description="Filter tipe SmartBox"),
    status: Optional[str] = Query(None, description="Filter status DVR/recording"),
    dvr_brand: Optional[str] = Query(None, description="Filter merek DVR/NVR"),
    location: Optional[str] = Query(None, description="Filter lokasi/kota"),
    client: Optional[str] = Query(None, description="Filter client"),
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
    sort_by: Optional[str] = Query(None, description="Kolom sorting"),
    sort_dir: Optional[str] = Query(None, description="Arah sorting: asc | desc"),
):
    """
    Exports fleet DVR telemetry data to professional Excel (.xlsx) file.
    """
    try:
        excel_stream = dvr_report_service.export_excel(
            search=search,
            gateway_type=gateway_type,
            status=status,
            dvr_brand=dvr_brand,
            location=location,
            client=client,
            date_range=date_range,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        from datetime import datetime
        date_str = datetime.now().strftime("%d%m%Y")
        filename = f"DVR_REPORT_{date_str}.xlsx"
        return Response(
            content=excel_stream.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting DVR report Excel: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate Excel export: {str(e)}")


@router.get("/reports/dvr/gateway/{gateway_id}/export-pdf")
def export_dvr_detail_pdf(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
):
    """
    Exports detailed DVR performance report to PDF (.pdf) format.
    """
    try:
        detail = dvr_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
        loc_clean = re.sub(r"[^\w\s-]", "", detail.get("location") or gateway_id).strip().replace(" ", "_")
        safe_range = (date_range or "current").replace(" ", "_").replace("/", "-")
        filename = f"DVR_Detail_{loc_clean}_{safe_range}.pdf"
        pdf_stream = dvr_report_service.export_detail_pdf(gateway_id=gateway_id, date_range=date_range)
        return Response(
            content=pdf_stream.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting DVR detail PDF: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF export: {str(e)}")


@router.get("/reports/dvr/gateway/{gateway_id}/detail", response_model=DVRReportGatewayDetailResponse)
def get_dvr_report_gateway_detail(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
):
    """
    Detailed performance telemetry for a specific gateway in DVR Report.
    """
    detail_data = dvr_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
    return {
        "status": True,
        "data": detail_data,
    }


@router.get("/reports/dvr/gateway/{gateway_id}/incident-evidence")
def get_dvr_report_incident_evidence(
    gateway_id: str,
    start_time: str = Query(..., description="Incident start time (YYYY-MM-DD HH:MM:SS WIB)"),
    end_time: Optional[str] = Query(None, description="Incident end time (YYYY-MM-DD HH:MM:SS WIB)"),
):
    """
    Real telemetry snapshot & timestamped NVR/DVR system logs around a specific DVR incident.
    """
    data = dvr_report_service.get_incident_evidence(
        gateway_id=gateway_id,
        start_time=start_time,
        end_time=end_time,
    )
    return {
        "status": True,
        "data": data,
    }


@router.get("/reports/health", response_model=HealthReportResponse)
def get_health_report(
    search: Optional[str] = Query(None, description="Search Device ID or Location"),
    gateway_type: Optional[str] = Query(None, description="Filter SmartBox type"),
    client: Optional[str] = Query(None, description="Filter by Client/Customer"),
    location: Optional[str] = Query(None, description="Filter location/city"),
    date_range: Optional[str] = Query(None, description="Filter date range"),
    sort_by: Optional[str] = Query(None, description="Sort field"),
    sort_dir: Optional[str] = Query("desc", description="Sort direction (asc|desc)"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(10, ge=1, le=100, description="Items per page"),
):
    """
    Historical Telemetry Report for System Health:
    - Multi-metric historical SLAs: Device Uptime/Downtime, CPU, RAM, Storage usage & health,
      System Temperature, and System Incident count.
    """
    try:
        report_data = health_report_service.get_report(
            search=search,
            gateway_type=gateway_type,
            client=client,
            location=location,
            date_range=date_range,
            sort_by=sort_by,
            sort_dir=sort_dir,
            page=page,
            page_size=page_size,
        )
        validated = HealthReportResponse(status=True, data=report_data)
        return validated
    except Exception as e:
        import traceback
        err_msg = traceback.format_exc()
        try:
            with open("error_health_report.log", "w", encoding="utf-8") as f:
                f.write(err_msg)
        except Exception:
            pass
        logger.error(f"Error in get_health_report: {err_msg}")
        raise e


@router.get("/reports/health/export")
@router.get("/reports/health/export-excel")
def export_health_report_excel(
    search: Optional[str] = Query(None, description="Search Device ID or Location"),
    gateway_type: Optional[str] = Query(None, description="Filter SmartBox type"),
    client: Optional[str] = Query(None, description="Filter by Client/Customer"),
    location: Optional[str] = Query(None, description="Filter location/city"),
    date_range: Optional[str] = Query(None, description="Filter date range"),
):
    """
    Exports fleet System Health telemetry data to professional Excel (.xlsx) file.
    """
    try:
        excel_stream = health_report_service.export_excel(
            search=search,
            gateway_type=gateway_type,
            client=client,
            location=location,
            date_range=date_range,
        )
        from datetime import datetime
        date_str = datetime.now().strftime("%d%m%Y")
        filename = f"HEALTH_REPORT_{date_str}.xlsx"
        return Response(
            content=excel_stream.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting Health report Excel: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate Excel export: {str(e)}")


@router.get("/reports/health/gateway/{gateway_id}/export-pdf")
def export_health_detail_pdf(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter rentang tanggal"),
):
    """
    Exports detailed System Health performance report to PDF (.pdf) format.
    """
    try:
        detail = health_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
        loc_clean = re.sub(r"[^\w\s-]", "", detail.get("location") or gateway_id).strip().replace(" ", "_")
        safe_range = (date_range or "current").replace(" ", "_").replace("/", "-")
        filename = f"Health_Detail_{loc_clean}_{safe_range}.pdf"
        pdf_stream = health_report_service.export_detail_pdf(gateway_id=gateway_id, date_range=date_range)
        return Response(
            content=pdf_stream.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting Health detail PDF: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate PDF export: {str(e)}")


@router.get("/reports/health/gateway/{gateway_id}/detail", response_model=HealthReportGatewayDetailResponse)
def get_health_report_gateway_detail(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Filter date range"),
):
    """
    Detailed performance telemetry for a specific device in System Health Report.
    """
    detail_data = health_report_service.get_gateway_detail(gateway_id=gateway_id, date_range=date_range)
    return {
        "status": True,
        "data": detail_data,
    }


@router.get("/reports/health/gateway/{gateway_id}/incident-evidence")
def get_health_report_incident_evidence(
    gateway_id: str,
    start_time: str = Query(..., description="Incident start time (YYYY-MM-DD HH:MM:SS WIB)"),
    end_time: Optional[str] = Query(None, description="Incident end time (YYYY-MM-DD HH:MM:SS WIB)"),
):
    """
    Real telemetry snapshot & timestamped Device/System logs around a specific Health incident.
    """
    data = health_report_service.get_incident_evidence(
        gateway_id=gateway_id,
        start_time=start_time,
        end_time=end_time,
    )
    return {"status": True, "data": data}


# =========================================================================
# REPORT SLA (COMPREHENSIVE FLEET SLA & AVAILABILITY)
# =========================================================================

@router.get("/reports/sla", response_model=SLAReportResponse)
def get_sla_report(
    search: Optional[str] = Query(None, description="Search Location or Device ID"),
    type: Optional[str] = Query(None, description="Filter SmartBox type"),
    sla_status: Optional[str] = Query(None, description="Filter SLA status (meet / breach)"),
    date_range: Optional[str] = Query(None, description="Date range"),
    client: Optional[str] = Query(None, description="Filter client / customer"),
    sort_by: Optional[str] = Query(None, description="Sort column"),
    sort_dir: Optional[str] = Query("desc", description="Sort direction (asc|desc)"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=5000, description="Items per page"),
):
    """
    Fleet-wide Service Level Agreement (SLA) & Availability performance report.
    """
    report = sla_report_service.get_report(
        search=search,
        gateway_type=type,
        sla_status=sla_status,
        date_range=date_range,
        client=client,
        sort_by=sort_by,
        sort_dir=sort_dir,
        page=page,
        page_size=page_size,
    )
    return {
        "status": True,
        "data": report,
    }


@router.get("/reports/sla/export-excel")
def export_sla_report_excel(
    search: Optional[str] = Query(None),
    type: Optional[str] = Query(None),
    sla_status: Optional[str] = Query(None),
    date_range: Optional[str] = Query(None),
    client: Optional[str] = Query(None),
):
    """
    Export fleet SLA compliance report to professional Excel spreadsheet (.xlsx).
    """
    try:
        from datetime import datetime
        excel_stream = sla_report_service.export_excel(
            search=search,
            gateway_type=type,
            sla_status=sla_status,
            date_range=date_range,
            client=client,
        )
        date_str = datetime.now().strftime("%d%m%Y")
        filename = f"SLA_REPORT_{date_str}.xlsx"
        return Response(
            content=excel_stream.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting SLA report to Excel: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to generate Excel export: {str(e)}")


@router.get("/reports/sla/gateway/{gateway_id}/export-pdf")
def export_sla_detail_pdf(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Report active date range"),
):
    """
    Export detailed SLA compliance report for a single device to PDF (.pdf).
    """
    try:
        detail = sla_report_service.get_gateway_detail(gateway_id, date_range=date_range)
        loc_clean = re.sub(r"[^\w\s-]", "", detail.get("location") or gateway_id).strip().replace(" ", "_")
        safe_range = (date_range or "current").replace(" ", "_").replace("/", "-")
        filename = f"SLA_Detail_{loc_clean}_{safe_range}.pdf"
        pdf_stream = sla_report_service.export_detail_pdf(gateway_id=gateway_id, date_range=date_range)
        return Response(
            content=pdf_stream.getvalue(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as e:
        logger.error(f"Error exporting SLA detail PDF for {gateway_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate SLA PDF export: {str(e)}")


@router.get("/reports/sla/gateway/{gateway_id}/detail", response_model=SLAReportGatewayDetailResponse)
def get_sla_report_gateway_detail(
    gateway_id: str,
    date_range: Optional[str] = Query(None, description="Report active date range"),
):
    """
    Get detailed SLA compliance, metrics breakdown, timeline and event history for a single gateway.
    """
    try:
        detail = sla_report_service.get_gateway_detail(gateway_id, date_range=date_range)
        return {
            "status": True,
            "data": detail,
        }
    except Exception as e:
        logger.error(f"Error fetching SLA gateway detail for {gateway_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch SLA gateway detail: {str(e)}")



# =========================================================================
# GATEWAY INCIDENT & DOWNTIME ALERTS
# =========================================================================

@router.get("/overview")
def get_overview_summary(db: Session = Depends(get_db)):
    """
    Aggregates unified real-time fleet overview, domain KPIs, active device incidents
    (offline, cellular, DVR, system health), recent incident alerts, and telemetry charts.
    """
    from app.services.overview_service import overview_service
    data = overview_service.get_overview(db=db)
    return {
        "status": True,
        "data": data,
    }


@router.get("/overview/offline-diagnostics")
def get_overview_offline_diagnostics(
    category: str = Query("offline", description="offline | system_warning | system_critical | cellular_issue | dvr_not_recording | dvr_disconnected"),
    current_user: User = Depends(get_current_user),
):
    """
    Returns unified root-cause diagnostics & last telemetry evidence for the selected
    Overview category (reusing live monitoring services and aiops_diagnostics_service).
    """
    from app.services.overview_service import overview_service
    data = overview_service.get_offline_diagnostics(category=category)
    return {
        "status": True,
        "data": data,
    }


@router.get("/incident-alerts")
def get_incident_alerts(
    device_id: Optional[str] = Query(None, description="Filter spesifik ID Gateway (e.g. gw-590c9399)"),
    category: Optional[str] = Query(None, description="Filter kategori: POWER, CELLULAR, CCTV_NVR, STORAGE, SYSTEM, NETWORK"),
    severity: Optional[str] = Query(None, description="Filter tingkat keparahan: CRITICAL, HIGH, WARNING, INFO"),
    status: Optional[str] = Query(None, description="Filter status: ACTIVE, RESOLVED"),
    search: Optional[str] = Query(None, description="Pencarian teks bebas (ID, Lokasi, Judul, Pesan)"),
    limit: int = Query(50, ge=1, le=200, description="Jumlah data per halaman"),
    offset: int = Query(0, ge=0, description="Offset data untuk pagination"),
    db: Session = Depends(get_db),
):
    """
    Mengambil riwayat kejadian/incident alert gateway (drop tegangan listrik, mati mendadak,
    kartu SIM dicabut, kabel LAN terputus, kamera offline, dsb.) dengan penjelasan dan rekomendasi yang mudah dipahami.
    """
    result = incident_alert_service.get_incident_alerts(
        db=db,
        device_id=device_id,
        category=category,
        severity=severity,
        status=status,
        search=search,
        limit=limit,
        offset=offset,
    )
    return result


@router.get("/incident-alerts/summary")
def get_incident_alerts_summary(
    device_id: Optional[str] = Query(None, description="Filter ringkasan untuk spesifik ID Gateway"),
    db: Session = Depends(get_db),
):
    """
    Mengambil ringkasan statistik alert dan kejadian insiden (total, active, critical, warning, power, cellular, cctv).
    """
    stats = incident_alert_service.get_summary_stats(db=db, device_id=device_id)
    return {
        "status": True,
        "data": stats,
    }


@router.post("/refresh-cache")
@router.post("/reload-cache")
def reload_telemetry_cache(current_user: User = Depends(get_current_user)):
    """
    Clears in-memory telemetry caches across all services (System Health, Cellular, DVR, Reports),
    re-hydrates fresh gateway state from PostgreSQL excluding soft-deleted records (WHERE deleted_at IS NULL),
    and updates disk cache file.
    """
    try:
        from app.services.sla_calculator_service import sla_calculator_service
        if hasattr(sla_calculator_service, "_sla_mem_cache"):
            sla_calculator_service._sla_mem_cache.clear()

        system_health_service.reload_telemetry_cache()
        cellular_service.reload_telemetry_cache()
        dvr_service.reload_telemetry_cache()
        cellular_report_service.reload_telemetry_cache()
        dvr_report_service.reload_telemetry_cache()
        health_report_service.reload_telemetry_cache()
        sla_report_service.reload_telemetry_cache()

        count = len(system_health_service._live_gateways)
        return {
            "status": True,
            "message": "Telemetry cache successfully flushed and reloaded from database",
            "total_gateways": count,
        }
    except Exception as e:
        logger.error(f"Failed to reload telemetry cache: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to reload telemetry cache: {str(e)}")


@router.get("/analytics/incidents")
def get_incident_analytics(
    month: Optional[str] = Query(None, description="Month format YYYY-MM (e.g. 2026-11)"),
    date: Optional[str] = Query(None, description="Date format YYYY-MM-DD (e.g. 2026-11-20)"),
    client: Optional[str] = Query(None, description="Client filter"),
    search: Optional[str] = Query(None, description="Search keyword"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Returns unified Incident & Outage Analytics:
    - Monthly trend (daily failure frequency per metric)
    - Top root causes per day and per month
    - Offline / impacted gateways with primary root causes
    - High-level KPIs and incident stream
    """
    data = analytics_service.get_incident_analytics(
        db=db,
        month=month,
        selected_date=date,
        client_name=client,
        search=search,
        limit=limit,
        offset=offset
    )
    return data


# ==============================================================================
# FLEET INSIGHTS & SLA RELIABILITY ANALYTICS ENDPOINTS
# ==============================================================================

from app.services.fleet_analytics_service import fleet_analytics_service


@router.get("/analytics/overview")
def get_analytics_overview(
    client: str = Query("all"),
    current_user: User = Depends(get_current_user),
):
    return {"status": True, "data": fleet_analytics_service.get_overview(client=client)}


@router.get("/analytics/trend")
def get_analytics_trend(
    granularity: str = Query("hour", pattern="^(hour|day)$"),
    days: int = Query(7, ge=1, le=30),
    client: str = Query("all"),
    current_user: User = Depends(get_current_user),
):
    return {"status": True, "data": fleet_analytics_service.get_trend(granularity=granularity, days=days, client=client)}


@router.get("/analytics/incident-trend")
def get_analytics_incident_trend(
    granularity: str = Query("hour", pattern="^(hour|day)$"),
    days: int = Query(7, ge=1, le=30),
    client: str = Query("all"),
    current_user: User = Depends(get_current_user),
):
    return {
        "status": True,
        "data": fleet_analytics_service.get_incident_trend(granularity=granularity, days=days, client=client),
    }


@router.get("/analytics/point-detail")
def get_analytics_point_detail(
    bucket_utc: str = Query(...),
    granularity: str = Query("hour", pattern="^(hour|day)$"),
    client: str = Query("all"),
    current_user: User = Depends(get_current_user),
):
    try:
        data = fleet_analytics_service.get_point_detail(bucket_utc=bucket_utc, granularity=granularity, client=client)
        return {"status": True, "data": data}
    except ValueError:
        raise HTTPException(status_code=400, detail="Format bucket_utc harus YYYY-MM-DD HH:MM:SS")


@router.get("/analytics/device-incidents")
def get_analytics_device_incidents(
    device_id: str = Query(...),
    current_user: User = Depends(get_current_user),
):
    return {"status": True, "data": fleet_analytics_service.get_device_all_incidents(device_id=device_id)}


@router.get("/analytics/device-logs")
def get_analytics_device_logs(
    device_id: str = Query(...),
    bucket_utc: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
):
    return {"status": True, "data": fleet_analytics_service.get_device_logs_detail(device_id=device_id, bucket_utc=bucket_utc)}


@router.get("/analytics/sla")
def get_analytics_sla(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    client: str = Query("all"),
    current_user: User = Depends(get_current_user),
):
    return {
        "status": True,
        "data": fleet_analytics_service.get_sla_analytics(start_date=start_date, end_date=end_date, client=client),
    }


@router.post("/analytics/sync")
def sync_analytics_cache(
    current_user: User = Depends(get_current_user),
):
    fleet_analytics_service.invalidate_cache()
    return {"status": True, "data": fleet_analytics_service.get_overview()}


# =========================================================================
# PREDICTIVE MAINTENANCE (CATBOOST ML INTEGRATION)
# =========================================================================

@router.get("/predictive/dashboard")
def get_predictive_dashboard(
    module: str = Query("system_health", description="system_health | cellular | dvr"),
    search: Optional[str] = Query(None),
    client: Optional[str] = Query(None),
    severity: Optional[str] = Query(None),
    variant: Optional[str] = Query(None),
    sort_by: str = Query("prob_pct"),
    sort_order: str = Query("desc"),
    page: int = Query(1, ge=1),
    page_size: int = Query(15, ge=1, le=100),
    current_user: User = Depends(get_current_user),
):
    """Returns CatBoost predictive risk watchlist & KPI summary for a specific module."""
    from app.services.predictive_service import predictive_service

    allowed_client = None
    if getattr(current_user, "client", None) and getattr(current_user.client, "name", None):
        role_name = (getattr(current_user.role, "name", "") or "").lower()
        if "super" not in role_name and "developer" not in role_name and "admin" not in role_name:
            allowed_client = current_user.client.name

    data = predictive_service.get_module_dashboard(
        module=module,
        search=search,
        client=client,
        severity=severity,
        variant=variant,
        sort_by=sort_by,
        sort_order=sort_order,
        page=page,
        page_size=page_size,
        allowed_client=allowed_client,
    )
    return {"status": True, "data": data}


@router.get("/predictive/device/{gateway_id}")
def get_predictive_device_detail(
    gateway_id: str,
    current_user: User = Depends(get_current_user),
):
    """Returns 3-module CatBoost predictions, 48h telemetry trend, and technician SOP for one gateway."""
    from app.services.predictive_service import predictive_service

    detail = predictive_service.get_device_detail(gateway_id)
    if not detail:
        raise HTTPException(status_code=404, detail=f"Predictive data for gateway '{gateway_id}' not found")
    return {"status": True, "data": detail}


@router.post("/predictive/refresh")
def refresh_predictive_inference(
    current_user: User = Depends(get_current_user),
):
    """Manually triggers fresh 72h PostgreSQL -> CatBoost ML batch inference."""
    from app.services.predictive_service import predictive_service

    res = predictive_service.sync_from_database()
    return {"status": True, "data": res}







