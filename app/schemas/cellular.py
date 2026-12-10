from typing import List, Optional, Union, Dict, Any
from pydantic import BaseModel


class DeviceSummary(BaseModel):
    name: str
    model: str
    total: int
    online: int
    offline: int
    degraded: int
    warning: Optional[int] = None


class CellularSummary(BaseModel):
    total_gateways: int
    online: int
    online_percent: float
    connected: Optional[int] = None
    connected_percent: Optional[float] = None
    cellular_issue: Optional[int] = None
    cellular_issue_percent: Optional[float] = None
    offline: int
    offline_percent: float
    degraded: int
    degraded_percent: float
    warning: Optional[int] = None
    warning_percent: Optional[float] = None
    smartbox_hitam: DeviceSummary
    smartbox_putih: DeviceSummary


class DonutSlice(BaseModel):
    label: str
    count: int
    percent: float
    color: str


class DonutChart(BaseModel):
    total_label: str
    total_count: int
    total_percent: float
    slices: List[DonutSlice]


class TimelinePoint(BaseModel):
    time: str
    value: float


class MetricChart(BaseModel):
    avg: str
    max: Optional[str] = None
    min: Optional[str] = None
    timeline: List[TimelinePoint]


class CellularCharts(BaseModel):
    cpu_modem_comm: DonutChart
    modem_network_status: DonutChart
    signal_strength: MetricChart
    modem_temperature: MetricChart


class CellularGatewayItem(BaseModel):
    no: int
    id: str
    device_uuid: Optional[str] = None
    customer: Optional[str] = "-"
    client_name: Optional[str] = "-"
    location: str
    type: str
    model: str
    modem: str
    provider: str
    sim_status: str
    cpu_modem: str
    network: str
    signal_rsrp: str
    signal_bars: int
    modem_temp: str
    status: str
    uptime: Optional[str] = "-"
    incident_count: Optional[int] = 0
    trouble_events_count: Optional[int] = 0
    last_update: str
    reason: Optional[str] = None
    reason_desc: Optional[str] = None
    evidence: Optional[Dict[str, Any]] = None
    last_valid_provider: Optional[str] = None
    last_valid_rsrp: Optional[str] = None

    class Config:
        extra = "allow"


class PaginationInfo(BaseModel):
    total_items: int
    total_pages: int
    current_page: int
    page_size: int
    showing_start: int
    showing_end: int


class CellularDashboardData(BaseModel):
    summary: CellularSummary
    charts: CellularCharts
    gateways: List[CellularGatewayItem]
    pagination: PaginationInfo
    client_options: Optional[List[str]] = None


class CellularDashboardResponse(BaseModel):
    status: bool
    data: CellularDashboardData


class CPUModemDetail(BaseModel):
    status: str
    message: str
    port: str
    baudrate: int
    driver: str
    last_check: str


class SignalHistoryPoint(BaseModel):
    date: str
    date_iso: str
    date_key: str
    day: int
    time: str
    hour: int
    value: float


class SignalStrengthDetail(BaseModel):
    rsrp: Optional[int] = None
    unit: str = "dBm"
    max_rsrp: Optional[str] = "-"
    min_rsrp: Optional[str] = "-"
    avg_rsrp: Optional[str] = "-"
    sparkline: List[float] = []
    max_time: Optional[str] = None
    min_time: Optional[str] = None
    csq: Optional[int] = None
    history: Optional[List[SignalHistoryPoint]] = None
    period_start: Optional[str] = None
    period_end: Optional[str] = None
    disconnect_hour: Optional[int] = None


class NetworkSIMDetail(BaseModel):
    network_type: str
    network_sub: str
    operator: str
    sim_status: str
    imsi: str
    iccid: str
    phone_number: Optional[str] = None
    quota_info: Optional[str] = None
    quota_main_gb: Optional[float] = None
    data_upload: str
    data_download: str
    roaming: str


class ModemTempDetail(BaseModel):
    temperature: int
    unit: str
    max_temp: str
    min_temp: str
    avg_temp: str
    sparkline: List[float]
    max_time: Optional[str] = None
    min_time: Optional[str] = None


class CellularEventItem(BaseModel):
    id: Optional[str] = None
    title: str
    time: str
    end_time: Optional[str] = None
    status: str = "success"
    duration: Optional[str] = None
    category: Optional[str] = None
    event_type: Optional[str] = "activity"
    type: Optional[str] = None
    epoch: Optional[float] = None
    evidence: Optional[str] = None
    is_active: Optional[bool] = None


class CellularGatewayDetailData(BaseModel):
    id: str
    device_uuid: Optional[str] = None
    customer: Optional[str] = "-"
    client_name: Optional[str] = "-"
    location: str
    type: str
    model: str
    modem: str
    provider: str
    sim_card: str
    ip_address: str
    last_update: str
    status: Optional[str] = "Online"
    service_status: str
    cpu_modem: CPUModemDetail
    signal_strength: SignalStrengthDetail
    network_sim: NetworkSIMDetail
    modem_temperature: ModemTempDetail
    events: Optional[List[CellularEventItem]] = None
    incident_events: Optional[List[CellularEventItem]] = None
    activity_events: Optional[List[CellularEventItem]] = None
    last_incident: Optional[Dict[str, Any]] = None
    reason: Optional[str] = None
    reason_desc: Optional[str] = None
    evidence: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None
    evidence_badge: Optional[str] = None
    evidence_verdict: Optional[str] = None

    class Config:
        extra = "allow"


class CellularGatewayDetailResponse(BaseModel):
    status: bool
    data: CellularGatewayDetailData

