import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models.base_models import Device

logger = logging.getLogger(__name__)

try:
    from pathlib import Path as _Path
    from dotenv import load_dotenv as _load_dotenv
    _load_dotenv(_Path(__file__).resolve().parents[2] / ".env", override=False)
except Exception:
    pass


def _env_str(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


class HostProbeService:
    """
    Lightweight 2-Layer Host Reachability Lazy Probe Service.
    - Only probes devices that have `vpn_ip` configured AND whose MQTT telemetry has been silent > 15 minutes.
    - Default background loop: non-intrusive TCP:22 connect + optional SSH banner read (no login required).
    - Production: direct async TCP connect over server VPN (`ppp0`, 10.1.0.0/16).
    - Local dev (optional): if `HOST_PROBE_SSH_JUMP_HOST` is set in `.env`, tunnels TCP:22 probes via `paramiko` direct-tcpip.
    - On-demand deep check (`deep=True`): optional strict read-only `pgrep -af nms.py` + `uptime` via SSH using `.env` credentials.
    - Includes VPN-reconnect guard so temporary `ppp0` hiccups do not overwrite `host_reachable` with false negatives.
    """

    PROBE_INTERVAL_SECONDS = 300       # Run lazy probe cycle every 5 minutes
    MQTT_SILENT_MINUTES = 15           # Only probe devices silent on MQTT for > 15 minutes
    TCP_TIMEOUT_SECONDS = 2.0          # Fast timeout per socket
    MAX_CONCURRENCY = 50               # Parallel async probes (direct mode)
    JUMP_MAX_WORKERS = 15              # Bounded parallel channels (local jump mode)

    def __init__(self):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._alerted_agent_down: set = set()

    @staticmethod
    def _get_jump_config() -> Optional[Dict[str, Any]]:
        host = _env_str("HOST_PROBE_SSH_JUMP_HOST")
        if not host:
            return None
        return {
            "host": host,
            "port": int(_env_str("HOST_PROBE_SSH_JUMP_PORT", "22") or "22"),
            "username": _env_str("HOST_PROBE_SSH_JUMP_USER", "root"),
            "password": _env_str("HOST_PROBE_SSH_JUMP_PASSWORD"),
        }

    @staticmethod
    def _is_smartbox_putih(dev: Device) -> bool:
        hw = str(getattr(dev, "hardware_model", "") or "").lower()
        prop = getattr(dev, "property", None) or {}
        variant = str(prop.get("variant") or prop.get("flag") or "").lower()
        return any(k in hw or k in variant for k in ("putih", "dusun", "rk3328", "dsgw"))

    def _probe_single_via_jump_transport(self, transport: Any, ip: str, port: int = 22) -> Dict[str, Any]:
        """Read-only TCP:port + SSH banner check tunneled through an existing Paramiko jump transport."""
        t0 = time.perf_counter()
        chan = None
        try:
            chan = transport.open_channel(
                "direct-tcpip",
                (ip, port),
                ("127.0.0.1", 0),
                timeout=self.TCP_TIMEOUT_SECONDS + 0.5,
            )
            chan.settimeout(1.5)
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            banner = None
            try:
                raw = chan.recv(120)
                if raw:
                    banner = raw.decode("utf-8", errors="ignore").strip().splitlines()[0][:120]
            except Exception:
                pass
            return {
                "reachable": True,
                "latency_ms": latency_ms,
                "ssh_banner": banner,
                "error": None,
            }
        except Exception as e:
            return {
                "reachable": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "ssh_banner": None,
                "error": str(e)[:160],
            }
        finally:
            if chan is not None:
                try:
                    chan.close()
                except Exception:
                    pass

    def _probe_batch_sync(self, targets: List[Tuple[Any, str, str, int]]) -> Tuple[List[Tuple[Any, str, Dict[str, Any]]], bool]:
        """
        Probes targets either directly via asyncio (production) or via SSH jump host (local dev).
        Returns (results, transport_ok).
        """
        jump_cfg = self._get_jump_config()
        if not jump_cfg:
            return asyncio.run(self._probe_batch(targets)), True

        import paramiko
        jump_client = paramiko.SSHClient()
        jump_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            jump_client.connect(
                hostname=jump_cfg["host"],
                port=jump_cfg["port"],
                username=jump_cfg["username"],
                password=jump_cfg["password"],
                timeout=8,
                banner_timeout=8,
            )
            transport = jump_client.get_transport()
            if not transport or not transport.is_active():
                return [], False

            def _worker(item):
                dev_id, dev_name, ip, port = item
                return (dev_id, dev_name, self._probe_single_via_jump_transport(transport, ip, port))

            workers = min(self.JUMP_MAX_WORKERS, max(1, len(targets)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_worker, targets))
            return results, True
        except Exception as e:
            logger.warning(f"[HostProbe] SSH jump host {jump_cfg['host']} unreachable: {e}")
            return [], False
        finally:
            try:
                jump_client.close()
            except Exception:
                pass

    def _deep_probe_nms_readonly(self, ip: str, port: int, is_white: bool) -> Dict[str, Any]:
        """
        On-demand STRICT READ-ONLY SSH check to distinguish:
          - NMS_DAEMON_STOPPED: host alive via VPN, but `nms.py` is not running
          - MQTT_STUCK_CGNAT: host & `nms.py` alive via VPN, but MQTT 1883 telemetry is stalled
        Uses credentials strictly from `.env` (never hardcoded). Never writes/reboots/touches watchdog.
        """
        if is_white:
            user = _env_str("SMB_PUTIH_SSH_USER", "root")
            password = _env_str("SMB_PUTIH_SSH_PASSWORD")
            variant_label = "SmartBox Putih"
        else:
            user = _env_str("SMB_HITAM_SSH_USER", "pqube")
            password = _env_str("SMB_HITAM_SSH_PASSWORD")
            variant_label = "SmartBox Hitam"

        if not password:
            return {
                "checked": False,
                "variant": variant_label,
                "verdict": None,
                "detail": "SSH credentials not configured in .env for deep check",
            }

        import paramiko
        jump_cfg = self._get_jump_config()
        jump_client = None
        target_client = paramiko.SSHClient()
        target_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            sock = None
            if jump_cfg:
                jump_client = paramiko.SSHClient()
                jump_client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                jump_client.connect(
                    hostname=jump_cfg["host"],
                    port=jump_cfg["port"],
                    username=jump_cfg["username"],
                    password=jump_cfg["password"],
                    timeout=6,
                )
                sock = jump_client.get_transport().open_channel(
                    "direct-tcpip", (ip, port), ("127.0.0.1", 0), timeout=4
                )

            target_client.connect(
                hostname=ip,
                port=port,
                username=user,
                password=password,
                sock=sock,
                timeout=5,
                auth_timeout=5,
                banner_timeout=5,
                look_for_keys=False,
                allow_agent=False,
            )
            # STRICT READ-ONLY COMMANDS ONLY (never writes, never touches watchdog/relay)
            ro_cmd = "pgrep -af 'nms\\.py' 2>/dev/null | head -n 5; echo '---UPTIME---'; uptime 2>/dev/null"
            _, stdout, _stderr = target_client.exec_command(ro_cmd, timeout=4)
            out = stdout.read().decode("utf-8", errors="ignore").strip()

            parts = out.split("---UPTIME---", 1)
            pgrep_out = parts[0].strip()
            uptime_out = parts[1].strip() if len(parts) > 1 else ""
            nms_lines = [l.strip() for l in pgrep_out.splitlines() if l.strip() and "pgrep" not in l]
            nms_running = len(nms_lines) > 0

            if nms_running:
                verdict = "MQTT_STUCK_CGNAT"
                detail = "Host & nms.py are running via VPN, but MQTT port 1883 telemetry is stalled"
            else:
                verdict = "NMS_DAEMON_STOPPED"
                detail = "Host is reachable via VPN, but nms.py process is not running"

            return {
                "checked": True,
                "variant": variant_label,
                "nms_running": nms_running,
                "nms_processes": nms_lines[:3],
                "uptime": uptime_out[:120],
                "verdict": verdict,
                "detail": detail,
            }
        except Exception as e:
            return {
                "checked": False,
                "variant": variant_label,
                "verdict": None,
                "detail": f"SSH read-only check failed: {str(e)[:120]}",
            }
        finally:
            try:
                target_client.close()
            except Exception:
                pass
            if jump_client is not None:
                try:
                    jump_client.close()
                except Exception:
                    pass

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

    def probe_device_now(self, db: Session, dev: Device, deep: bool = False) -> Dict[str, Any]:
        """
        Manual on-demand TCP:22 probe for a single device (used by POST /api/v1/devices/{id}/probe).
        When `deep=True` and host is reachable, runs a strict read-only SSH check for `nms.py`.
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
        batch_res, transport_ok = self._probe_batch_sync([(dev.id, dev.name, ip, port)])
        if not transport_ok or not batch_res:
            return {
                "device_id": str(dev.id),
                "device_name": dev.name,
                "vpn_ip": ip,
                "ssh_port": port,
                "probed": False,
                "reachable": None,
                "message": "VPN / SSH jump transport unavailable right now.",
            }
        result = batch_res[0][2]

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

        deep_info = None
        if deep and result["reachable"]:
            deep_info = self._deep_probe_nms_readonly(ip, port, self._is_smartbox_putih(dev))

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
            "deep_check": deep_info,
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
            vpn_degraded = False
            newly_agent_down_devs: List[Tuple[str, str, str, str]] = []
            if targets:
                prev_reachable_set = {str(dev_id) for dev_id, *_rest, prev_reach in configured if prev_reach is True}
                results, transport_ok = self._probe_batch_sync(targets)
                if not transport_ok:
                    vpn_degraded = True
                    logger.warning("[HostProbe] Transport unavailable — skipping DB overwrite this cycle.")
                else:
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

                    # VPN-reconnect guard: if >= 5 silent targets were probed, 0 responded,
                    # AND at least one of them was previously reachable, assume VPN ppp0 is reconnecting.
                    had_prev_reachable = any(str(t[0]) in prev_reachable_set for t in targets)
                    if len(targets) >= 5 and agent_down == 0 and had_prev_reachable:
                        vpn_degraded = True
                        logger.warning(
                            f"[HostProbe] VPN-reconnect guard triggered: 0/{len(targets)} targets reachable "
                            f"(previously reachable hosts present). Skipping host_reachable=FALSE overwrite."
                        )
                    else:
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
                "vpn_degraded": vpn_degraded,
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

            is_probe_fresh = False
            if last_host_seen_at is not None:
                seen_utc = (
                    last_host_seen_at.replace(tzinfo=_tz.utc)
                    if last_host_seen_at.tzinfo is None
                    else last_host_seen_at.astimezone(_tz.utc)
                )
                age_sec = (datetime.now(_tz.utc) - seen_utc).total_seconds()
                is_probe_fresh = age_sec <= 900  # Only trust SSH probe result <= 15 minutes old

            if vpn_ip and host_reachable is True and is_probe_fresh:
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
