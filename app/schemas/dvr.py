from typing import List, Optional, Union, Dict, Any
from pydantic import BaseModel


class DVRSummary(BaseModel):
    total_gateways: int
    online: Optional[int] = None
    online_percent: Optional[float] = None
    recording_normal: int
    recording_normal_percent: float
    good: Optional[int] = None
    good_percent: Optional[float] = None
    issue: int
    issue_percent: float
    warning: Optional[int] = None
    warning_percent: Optional[float] = None
    offline: int
    offline_percent: float
    total_kamera: int
    kamera_online: int
    kamera_no_video: int
    kamera_offline: int
    total_storage_tb: int
    storage_used_tb: int
    storage_warning_tb: int
    storage_critical_tb: int


class DonutSlice(BaseModel):
    label: str
    count: int
    percent: float
    color: str


class DonutChart(BaseModel):
    total_label: str
    total_count: int
    slices: List[DonutSlice]


class TimelinePoint(BaseModel):
    time: str
    value: float


class MetricChart(BaseModel):
    avg: str
    max: Optional[str] = None
    min: Optional[str] = None
    timeline: List[TimelinePoint]


class DVRCharts(BaseModel):
    cpu_dvr_comm: DonutChart
    status_kamera: DonutChart
    recording_status: DonutChart
    storage_usage: MetricChart


class DVRGatewayItem(BaseModel):
    no: int
    id: str
    device_uuid: Optional[str] = None
    customer: Optional[str] = "-"
    client_name: Optional[str] = "-"
    location: str
    type: str
    has_dvr: Optional[bool] = True
    dvr_model: str
    status: str = "Online"
    is_connected: Optional[bool] = False
    is_offline: Optional[bool] = False
    ip_address: Optional[str] = None
    cpu_dvr: str
    total_kamera: int
    kamera_online: Optional[Union[int, float, str]] = 0
    kamera_no_video: Optional[Union[int, float, str]] = 0
    kamera_offline: Optional[Union[int, float, str]] = 0
    recording_status: str
    storage_usage_percent: Optional[Union[int, float, str]] = None
    dvr_health: str
    last_update: str
    reason: Optional[str] = None
    reason_desc: Optional[str] = None
    evidence: Optional[Dict[str, Any]] = None

    class Config:
        extra = "allow"


class PaginationInfo(BaseModel):
    total_items: int
    total_pages: int
    current_page: int
    page_size: int
    showing_start: int
    showing_end: int


class DVRDashboardData(BaseModel):
    summary: DVRSummary
    charts: DVRCharts
    gateways: List[DVRGatewayItem]
    pagination: PaginationInfo
    client_options: Optional[List[str]] = None


class DVRDashboardResponse(BaseModel):
    status: bool
    data: DVRDashboardData


class CPUDVRDetail(BaseModel):
    status: str
    message: str
    port: str
    response_time: str
    packet_loss: str
    last_check: str


class CameraStatusDetail(BaseModel):
    total: int
    online: int
    no_video: int
    offline: int
    percent: int
    sparkline: List[float]


class RecordingStorageDetail(BaseModel):
    status: str
    used_tb: float
    total_tb: float
    percent: Optional[int] = None
    retention_days: int
    sparkline: List[float]


class DVRHealthDetail(BaseModel):
    status: str
    hdd_status: str
    temperature: str
    fan_status: str
    bad_sector: int
    power_on_hours: Optional[int] = None
    health_percent: Optional[int] = None
    health_label: Optional[str] = None


class CameraChannelPreview(BaseModel):
    channel: int
    name: str
    status: str
    is_recording: bool
    fps: int
    resolution: str
    bitrate: str
    timestamp: str


class DVREventItem(BaseModel):
    id: Optional[str] = None
    title: str
    time: str
    end_time: Optional[str] = None
    status: str = "success"
    duration: Optional[str] = None
    epoch: Optional[float] = None
    evidence: Optional[str] = None
    is_active: Optional[bool] = None


class DVRGatewayDetailData(BaseModel):
    id: str
    device_uuid: Optional[str] = None
    customer: Optional[str] = "-"
    client_name: Optional[str] = "-"
    location: str
    type: str
    model: str
    dvr_model: str
    ip_address: str
    last_update: str
    status: Optional[str] = "Online"
    service_status: str
    cpu_dvr: CPUDVRDetail
    camera_status: CameraStatusDetail
    recording_storage: RecordingStorageDetail
    dvr_health: DVRHealthDetail
    cameras: List[CameraChannelPreview]
    firmware: Optional[str] = None
    serial_number: Optional[str] = None
    device_type: Optional[str] = None
    events: Optional[List[DVREventItem]] = None
    reason: Optional[str] = None
    reason_desc: Optional[str] = None
    evidence: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None

    class Config:
        extra = "allow"


class DVRGatewayDetailResponse(BaseModel):
    status: bool
    data: DVRGatewayDetailData

