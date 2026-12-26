"""Inspector liviano de solo lectura del enlace Wi-Fi hacia Cozmo (wlan0 / NetworkManager)."""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CozmoWifiStatus:
    """Instantánea serializable de la capa Wi-Fi entre la Raspberry Pi y Cozmo."""

    status: str  # 'ready' | 'associating' | 'disconnected' | 'unavailable'
    interface: str
    connection: str | None
    ssid: str | None
    ipv4: str | None
    signal_pct: int | None
    raw_state: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "interface": self.interface,
            "connection": self.connection,
            "ssid": self.ssid,
            "ipv4": self.ipv4,
            "signal_pct": self.signal_pct,
            "raw_state": self.raw_state,
        }


def parse_cozmo_wifi_outputs(
    *,
    interface: str,
    dev_status_out: str,
    ip_addr_out: str,
    wifi_list_out: str = "",
    target_subnet_prefix: str = "172.31.1.",
) -> CozmoWifiStatus:
    """Normaliza la salida de nmcli/ip en un estado determinista y testeable."""
    raw_state = "unknown"
    connection: str | None = None
    for line in dev_status_out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0].strip() == interface:
            raw_state = parts[1].strip().lower()
            conn = parts[2].strip()
            connection = conn if conn and conn != "--" else None
            break

    ipv4_match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/\d+", ip_addr_out)
    ipv4 = ipv4_match.group(1) if ipv4_match else None

    ssid: str | None = None
    signal_pct: int | None = None
    for line in wifi_list_out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0].strip() == "*":
            ssid = parts[1].strip() or None
            try:
                signal_pct = int(parts[2].strip())
            except ValueError:
                signal_pct = None
            break

    has_cozmo_ip = bool(ipv4 and ipv4.startswith(target_subnet_prefix))
    if raw_state == "connected" and has_cozmo_ip:
        status = "ready"
    elif "connecting" in raw_state or (raw_state == "connected" and not has_cozmo_ip):
        status = "associating"
    elif raw_state in ("disconnected", "unavailable", "unmanaged"):
        status = "disconnected"
    else:
        status = "disconnected"

    return CozmoWifiStatus(
        status=status,
        interface=interface,
        connection=connection,
        ssid=ssid,
        ipv4=ipv4,
        signal_pct=signal_pct,
        raw_state=raw_state,
    )


class CozmoWifiMonitor:
    """Consulta el estado real de wlan0 con caché corta (sin polling ni mutaciones)."""

    def __init__(
        self,
        *,
        interface: str = "wlan0",
        target_subnet_prefix: str = "172.31.1.",
        cache_ttl_s: float = 3.0,
    ) -> None:
        self._interface = interface
        self._target_subnet_prefix = target_subnet_prefix
        self._cache_ttl_s = max(0.5, float(cache_ttl_s))
        self._lock = threading.Lock()
        self._cached: CozmoWifiStatus | None = None
        self._cached_mono: float = 0.0

    def snapshot(self, *, force: bool = False) -> CozmoWifiStatus:
        now = time.monotonic()
        with self._lock:
            if not force and self._cached is not None and (now - self._cached_mono) < self._cache_ttl_s:
                return self._cached

        status = self._probe_system()
        with self._lock:
            self._cached = status
            self._cached_mono = time.monotonic()
        return status

    def _probe_system(self) -> CozmoWifiStatus:
        if not shutil.which("nmcli") or not shutil.which("ip"):
            return CozmoWifiStatus(
                status="unavailable",
                interface=self._interface,
                connection=None,
                ssid=None,
                ipv4=None,
                signal_pct=None,
                raw_state="unavailable",
            )
        try:
            dev_res = subprocess.run(
                ["nmcli", "-t", "-f", "DEVICE,STATE,CONNECTION", "dev", "status"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            ip_res = subprocess.run(
                ["ip", "-4", "addr", "show", self._interface],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            wifi_res = subprocess.run(
                [
                    "nmcli",
                    "-t",
                    "-f",
                    "IN-USE,SSID,SIGNAL",
                    "dev",
                    "wifi",
                    "list",
                    "--rescan",
                    "no",
                    "ifname",
                    self._interface,
                ],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
        except Exception:
            return CozmoWifiStatus(
                status="unavailable",
                interface=self._interface,
                connection=None,
                ssid=None,
                ipv4=None,
                signal_pct=None,
                raw_state="probe_error",
            )

        return parse_cozmo_wifi_outputs(
            interface=self._interface,
            dev_status_out=dev_res.stdout or "",
            ip_addr_out=ip_res.stdout or "",
            wifi_list_out=wifi_res.stdout or "",
            target_subnet_prefix=self._target_subnet_prefix,
        )
