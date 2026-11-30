import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.base_models import Device

logger = logging.getLogger(__name__)


class HostProbeService:
    """
    Lightweight 2-Layer Host Reachability Lazy Probe Service.
    - Only probes devices that have `vpn_ip` configured AND whose MQTT telemetry has been silent > 15 minutes.
    - Uses non-intrusive TCP connect + optional SSH banner read (no username/password/key required).
    - Runs up to 50 concurrent async probes (2s timeout each) -> 100 offline devices finish in ~4 seconds.
    - Updates ONLY `devices.host_reachable` and `devices.last_host_seen_at` (zero writes to telemetry history).
    """

    PROBE_INTERVAL_SECONDS = 300       # Run lazy probe cycle every 5 minutes
    MQTT_SILENT_MINUTES = 15           # Only probe devices silent on MQTT for > 15 minutes
    TCP_TIMEOUT_SECONDS = 2.0          # Fast timeout per socket
    MAX_CONCURRENCY = 50               # Parallel async probes

    def __init__(self):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._alerted_agent_down: set = set()

    async def _probe_single_tcp_ssh(self, ip: str, port: int = 22) -> Dict[str, Any]:
        """
        Attempts a lightweight TCP connection to (ip, port) and reads the initial SSH banner if present.
        Returns reachability, latency_ms, banner, and error (if any).
        """
        t0 = time.perf_counter()
        writer = None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, port),
                timeout=self.TCP_TIMEOUT_SECONDS,
            )
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            banner = None
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=1.0)
                if raw:
                    banner = raw.decode("utf-8", errors="ignore").strip()[:120]
            except Exception:
                # TCP connected even if banner didn't arrive within 1s -> host is still reachable
                pass
            return {
                "reachable": True,
                "latency_ms": latency_ms,
                "ssh_banner": banner,
                "error": None,
            }
        except asyncio.TimeoutError:
            return {
                "reachable": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "ssh_banner": None,
                "error": f"TCP timeout after {self.TCP_TIMEOUT_SECONDS}s",
            }
        except Exception as e:
            return {
                "reachable": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "ssh_banner": None,
                "error": str(e),
            }
        finally:
            if writer is not None:
                try:
                    writer.close()
                    await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
                except Exception:
                    pass

    async def _probe_batch(self, targets: List[Tuple[Any, str, str, int]]) -> List[Tuple[Any, str, Dict[str, Any]]]:
        """
        Probes a list of (device_uuid, device_name, vpn_ip, ssh_port) concurrently with bounded semaphore.
        """
        sem = asyncio.Semaphore(self.MAX_CONCURRENCY)

        async def _worker(dev_id, dev_name, ip, port):
            async with sem:
                res = await self._probe_single_tcp_ssh(ip, port)
                return (dev_id, dev_name, res)

        return await asyncio.gather(*[_worker(*t) for t in targets])

    def probe_device_now(self, db: Session, dev: Device) -> Dict[str, Any]:
        """
        Manual on-demand TCP:22 probe for a single device (used by POST /api/v1/devices/{id}/probe).
        Updates `devices.host_reachable` and `devices.last_host_seen_at` if reachable.
        """
        if not dev.vpn_ip or not dev.vpn_ip.strip():
            return {
                "device_id": str(dev.id),
                "device_name": dev.name,
                "vpn_ip": None,
                "ssh_port": dev.ssh_port or 22,
                "probed": False,
                "reachable": None,
                "message": "VPN / SSH IP belum diisi untuk device ini.",
            }

        ip = dev.vpn_ip.strip()
        port = int(dev.ssh_port or 22)
        result = asyncio.run(self._probe_single_tcp_ssh(ip, port))

        now_utc = datetime.utcnow()
        dev.host_reachable = result["reachable"]
        if result["reachable"]:
            dev.last_host_seen_at = now_utc
        db.commit()
        db.refresh(dev)

        # Check latest MQTT timestamp to determine 2-layer verdict
        latest_mqtt = db.execute(
            text(
                """
                SELECT recorded_at
                FROM gateway_telemetry_history
                WHERE device_id = :did
                ORDER BY recorded_at DESC
                LIMIT 1
                """
            ),
            {"did": dev.id},
        ).scalar()

        mqtt_active = bool(latest_mqtt and (now_utc - latest_mqtt) <= timedelta(minutes=self.MQTT_SILENT_MINUTES))
        if mqtt_active:
            layer_status = "ONLINE"
        elif result["reachable"]:
            layer_status = "AGENT_DOWN"
        else:
            layer_status = "OFFLINE"

        return {
            "device_id": str(dev.id),
            "device_name": dev.name,
            "vpn_ip": ip,
            "ssh_port": port,
            "probed": True,
            "reachable": result["reachable"],
            "latency_ms": result["latency_ms"],
            "ssh_banner": result["ssh_banner"],
            "error": result["error"],
            "mqtt_active": mqtt_active,
            "layer_status": layer_status,
            "last_host_seen_at": dev.last_host_seen_at.isoformat() if dev.last_host_seen_at else None,
        }

    def run_lazy_probe_cycle(self) -> Dict[str, Any]:
        """
        Runs 1 lazy probe cycle:
        1. Finds all active devices with `vpn_ip` configured.
        2. Checks which of them already reported MQTT within the last `MQTT_SILENT_MINUTES` -> marks `host_reachable = True` without probing.
        3. Probes ONLY the remaining MQTT-silent devices concurrently via TCP:ssh_port.
        4. Updates `devices.host_reachable` and `devices.last_host_seen_at` in PostgreSQL.
        """
        db = SessionLocal()
        try:
            configured = (
                db.query(Device.id, Device.name, Device.location, Device.vpn_ip, Device.ssh_port, Device.host_reachable)
                .filter(
                    Device.deleted_at.is_(None),
                    Device.is_active.is_(True),
                    Device.vpn_ip.isnot(None),
                    Device.vpn_ip != "",
                )
                .all()
            )
            if not configured:
                return {"configured": 0, "skipped_mqtt_online": 0, "probed": 0, "agent_down": 0, "hard_offline": 0}

            cutoff_utc = datetime.utcnow() - timedelta(minutes=self.MQTT_SILENT_MINUTES)
            active_rows = db.execute(
                text(
                    """
                    SELECT DISTINCT device_id
                    FROM gateway_telemetry_history
                    WHERE recorded_at >= :cutoff_utc
                    """
                ),
                {"cutoff_utc": cutoff_utc},
            ).fetchall()
            mqtt_online_ids = {str(r[0]) for r in active_rows}

            targets: List[Tuple[Any, str, str, int]] = []
            dev_meta_map: Dict[str, Tuple[str, str, str, int]] = {}
            mark_online_ids = []
            recovered_agent_devs: List[Tuple[str, str, str]] = []
            for dev_id, dev_name, dev_loc, vpn_ip, ssh_port, prev_reach in configured:
                did_str = str(dev_id)
                clean_ip = vpn_ip.strip()
                clean_port = int(ssh_port or 22)
                dev_meta_map[did_str] = (dev_name, dev_loc or "-", clean_ip, clean_port)
                if did_str in mqtt_online_ids:
                    if prev_reach is not True:
                        mark_online_ids.append(dev_id)
                    if did_str in self._alerted_agent_down:
                        self._alerted_agent_down.discard(did_str)
                        recovered_agent_devs.append((did_str, dev_name, dev_loc or "-"))
                else:
                    targets.append((dev_id, dev_name, clean_ip, clean_port))

            now_utc = datetime.utcnow()
            if mark_online_ids:
                db.execute(
                    text(
                        """
                        UPDATE devices
                        SET host_reachable = TRUE, last_host_seen_at = :now_utc
                        WHERE id = ANY(:ids)
                        """
                    ),
                    {"now_utc": now_utc, "ids": mark_online_ids},
                )

            agent_down = 0
            hard_offline = 0
            newly_agent_down_devs: List[Tuple[str, str, str, str]] = []
            if targets:
                results = asyncio.run(self._probe_batch(targets))
                reachable_ids = []
                unreachable_ids = []
                for dev_id, _dev_name, res in results:
                    did_str = str(dev_id)
                    if res["reachable"]:
                        reachable_ids.append(dev_id)
                        agent_down += 1
                        if did_str not in self._alerted_agent_down:
                            self._alerted_agent_down.add(did_str)
                            d_name, d_loc, d_ip, d_port = dev_meta_map[did_str]
                            newly_agent_down_devs.append((did_str, d_name, d_loc, f"{d_ip}:{d_port}"))
                    else:
                        unreachable_ids.append(dev_id)
                        hard_offline += 1
                        self._alerted_agent_down.discard(did_str)

                if reachable_ids:
                    db.execute(
                        text(
                            """
                            UPDATE devices
                            SET host_reachable = TRUE, last_host_seen_at = :now_utc
                            WHERE id = ANY(:ids)
                            """
                        ),
                        {"now_utc": now_utc, "ids": reachable_ids},
                    )
                if unreachable_ids:
                    db.execute(
                        text(
                            """
                            UPDATE devices
                            SET host_reachable = FALSE
                            WHERE id = ANY(:ids)
                            """
                        ),
                        {"ids": unreachable_ids},
                    )

            db.commit()

            # Dispatch anti-spam notifications (only on state transition!)
            if newly_agent_down_devs or recovered_agent_devs:
                try:
                    from app.services.notification.notification_service import notification_service
                    for _did, d_name, d_loc, ssh_addr in newly_agent_down_devs:
                        notification_service.dispatch_module_event(
                            db=db,
                            dev_id=d_name,
                            loc_name=d_loc,
                            metric="agent_down",
                            is_recovered=False,
                            rec_dt=now_utc,
                            reason=ssh_addr,
                        )
                    for _did, d_name, d_loc in recovered_agent_devs:
                        notification_service.dispatch_module_event(
                            db=db,
                            dev_id=d_name,
                            loc_name=d_loc,
                            metric="agent_down",
                            is_recovered=True,
                            rec_dt=now_utc,
                        )
                except Exception as ne:
                    logger.warning(f"[HostProbe] Notification dispatch error: {ne}")
            summary = {
                "configured": len(configured),
                "skipped_mqtt_online": len(configured) - len(targets),
                "probed": len(targets),
                "agent_down": agent_down,
                "hard_offline": hard_offline,
            }
            if targets:
                logger.info(f"[HostProbe] Lazy probe cycle complete: {summary}")
            return summary
        except Exception as e:
            logger.error(f"[HostProbe] Error during lazy probe cycle: {e}", exc_info=True)
            db.rollback()
            return {"error": str(e)}
        finally:
            db.close()

    def _loop(self):
        # Small initial delay so app startup finishes first
        if self._stop_event.wait(15):
            return
        while not self._stop_event.is_set():
            self.run_lazy_probe_cycle()
            self._stop_event.wait(self.PROBE_INTERVAL_SECONDS)

    def start_background_loop(self):
        if self._running:
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="HostLazyProbeThread", daemon=True)
        self._thread.start()
        self._running = True
        logger.info(
            f"[HostProbe] Background lazy probe started (interval={self.PROBE_INTERVAL_SECONDS}s, mqtt_silent>{self.MQTT_SILENT_MINUTES}m)"
        )

    def apply_agent_down_override(self, detail: Dict[str, Any], dev_id: str, is_online: bool) -> None:
        """
        Enriches an OFFLINE gateway detail dict with 2-layer host reachability verdict.
        - Does nothing (0 DB queries) when the device is already Online on MQTT.
        - When MQTT is offline AND `devices.host_reachable` is True, overrides `reason`, `reason_desc`,
          and `evidence` to 'Agent Down (Host Alive)' so ops knows the device is alive and reachable via SSH.
        """
        if is_online:
            return
        import uuid as _uuid
        from datetime import timezone as _tz

        db = SessionLocal()
        try:
            dev_uuid = None
            try:
                dev_uuid = _uuid.UUID(str(dev_id))
            except Exception:
                pass

            if dev_uuid:
                row = db.execute(
                    text("SELECT vpn_ip, ssh_port, host_reachable, last_host_seen_at FROM devices WHERE id = :uid OR name = :nm LIMIT 1"),
                    {"uid": dev_uuid, "nm": str(dev_id)},
                ).fetchone()
            else:
                row = db.execute(
                    text("SELECT vpn_ip, ssh_port, host_reachable, last_host_seen_at FROM devices WHERE name = :nm LIMIT 1"),
                    {"nm": str(dev_id)},
                ).fetchone()

            if not row:
                return

            vpn_ip, ssh_port, host_reachable, last_host_seen_at = row[0], int(row[1] or 22), row[2], row[3]
            detail["vpn_ip"] = vpn_ip
            detail["ssh_port"] = ssh_port
            detail["host_reachable"] = host_reachable

            if vpn_ip and host_reachable is True:
                WIB = _tz(timedelta(hours=7))
                host_seen_wib = None
                if last_host_seen_at:
                    dt_wib = (
                        last_host_seen_at.replace(tzinfo=_tz.utc).astimezone(WIB)
                        if last_host_seen_at.tzinfo is None
                        else last_host_seen_at.astimezone(WIB)
                    )
                    host_seen_wib = dt_wib.strftime("%d %b %H:%M WIB")
                host_addr = f"{vpn_ip}:{ssh_port}"
                detail["layer_status"] = "AGENT_DOWN"
                detail["reason"] = "Agent MQTT Down / Hilang (Host Hidup)"
                detail["reason_desc"] = (
                    f"Host {host_addr} masih merespon TCP/SSH (OS & internet hidup), "
                    "namun agent NMS tidak mengirim telemetri MQTT. Dapat langsung di-remote SSH untuk restart/reinstall agent."
                )
                detail["evidence"] = {
                    "badge": "Agent Down (Host Alive)",
                    "badge_color": "amber",
                    "metrics": f"SSH Host: {host_addr} (Reachable)",
                    "snippet": f"Host {host_addr} aktif merespon TCP/SSH, namun tidak ada telemetri MQTT. Service agent kemungkinan berhenti atau terhapus.",
                    "evidence_ts": host_seen_wib,
                }
        except Exception as e:
            logger.debug(f"[HostProbe] Could not apply agent_down override for {dev_id}: {e}")
        finally:
            db.close()

    def stop_background_loop(self):
        self._stop_event.set()
        self._running = False


host_probe_service = HostProbeService()
