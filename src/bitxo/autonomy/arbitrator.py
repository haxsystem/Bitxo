"""Árbitro de control en tiempo real (L0 Seguridad > L1 Manual > L2 Rutina > L3 Autónomo)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

VALID_AUTONOMY_MODES: tuple[str, ...] = ("companion", "focus", "play", "manual_only")


class ControlLevel(IntEnum):
    """Prioridad estricta del árbitro de control (menor número = mayor prioridad)."""

    SAFETY_REFLEX = 0
    MANUAL_OVERRIDE = 1
    ACTIVE_ROUTINE = 2
    AUTONOMOUS = 3

    @property
    def code(self) -> str:
        return f"L{int(self.value)}"


@dataclass(frozen=True)
class ArbitratorSnapshot:
    """Instantánea serializable del estado del árbitro de control."""

    level: ControlLevel
    level_code: str
    mode: str
    enabled: bool
    manual_lease_remaining_s: float
    safety_hold_remaining_s: float
    active_owner: str | None
    last_override_source: str | None
    override_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": int(self.level),
            "level_code": self.level_code,
            "mode": self.mode,
            "enabled": self.enabled,
            "manual_lease_remaining_s": round(self.manual_lease_remaining_s, 1),
            "safety_hold_remaining_s": round(self.safety_hold_remaining_s, 1),
            "active_owner": self.active_owner,
            "last_override_source": self.last_override_source,
            "override_count": self.override_count,
        }


class ControlArbitrator:
    """Garantiza preempción determinista (<50 ms) entre seguridad, usuario y autonomía."""

    def __init__(
        self,
        *,
        mode: str = "companion",
        enabled: bool = True,
        default_manual_lease_s: float = 20.0,
    ) -> None:
        if mode not in VALID_AUTONOMY_MODES:
            raise ValueError(f"Modo autónomo inválido: '{mode}'. Permitidos: {VALID_AUTONOMY_MODES}")
        self._lock = threading.RLock()
        self._mode: str = mode
        self._enabled: bool = bool(enabled)
        self._default_manual_lease_s: float = max(1.0, float(default_manual_lease_s))
        self._manual_lease_until: float = 0.0
        self._safety_hold_until: float = 0.0
        self._safety_latched: bool = False
        self._last_safety_reason: str | None = None
        self._last_override_source: str | None = None
        self._override_count: int = 0
        self._active_level: ControlLevel | None = None
        self._active_owner: str | None = None
        self._cancel_event: threading.Event = threading.Event()
        self._last_interrupt_reason: str | None = None

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def last_interrupt_reason(self) -> str | None:
        with self._lock:
            return self._last_interrupt_reason

    def set_default_manual_lease_s(self, lease_s: float) -> None:
        with self._lock:
            self._default_manual_lease_s = max(1.0, float(lease_s))

    def set_mode(self, mode: str) -> str:
        clean = str(mode).strip().lower()
        if clean not in VALID_AUTONOMY_MODES:
            raise ValueError(f"Modo autónomo inválido: '{mode}'. Permitidos: {VALID_AUTONOMY_MODES}")
        with self._lock:
            self._mode = clean
            if clean == "manual_only":
                self._last_interrupt_reason = "interrupted_manual"
                self._cancel_event.set()
            return self._mode

    def set_enabled(self, enabled: bool) -> bool:
        with self._lock:
            self._enabled = bool(enabled)
            if not self._enabled:
                self._last_interrupt_reason = "interrupted_manual"
                self._cancel_event.set()
            return self._enabled

    def set_safety_latched(self, latched: bool, reason: str | None = None) -> None:
        with self._lock:
            self._safety_latched = bool(latched)
            if latched:
                self._last_safety_reason = reason or self._last_safety_reason or "safety_reflex"
                self._last_interrupt_reason = "interrupted_safety"
                self._cancel_event.set()

    def notify_safety_reflex(
        self,
        reason: str,
        *,
        hold_s: float = 4.0,
        now: float | None = None,
    ) -> float:
        """Activa L0 y cancela de forma inmediata cualquier acción L2/L3."""
        t0 = time.perf_counter()
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._safety_hold_until = max(self._safety_hold_until, ts + max(0.5, float(hold_s)))
            self._last_safety_reason = reason
            self._last_interrupt_reason = "interrupted_safety"
            self._cancel_event.set()
        return (time.perf_counter() - t0) * 1000.0

    def request_manual_override(
        self,
        source: str,
        *,
        lease_s: float | None = None,
        now: float | None = None,
    ) -> float:
        """Activa L1 y cancela inmediatamente cualquier rutina autónoma; retorna latencia en ms."""
        t0 = time.perf_counter()
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            duration = self._default_manual_lease_s if lease_s is None else max(1.0, float(lease_s))
            self._manual_lease_until = max(self._manual_lease_until, ts + duration)
            self._last_override_source = source
            self._override_count += 1
            self._last_interrupt_reason = "interrupted_manual"
            self._cancel_event.set()
        return (time.perf_counter() - t0) * 1000.0

    def release_manual_override(self) -> None:
        """Libera anticipadamente el lease manual L1 para devolver el turno al compañero."""
        with self._lock:
            self._manual_lease_until = 0.0

    def current_level(self, *, now: float | None = None) -> ControlLevel:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if self._safety_latched or ts < self._safety_hold_until:
                return ControlLevel.SAFETY_REFLEX
            if ts < self._manual_lease_until or self._mode == "manual_only" or not self._enabled:
                return ControlLevel.MANUAL_OVERRIDE
            if self._active_level == ControlLevel.ACTIVE_ROUTINE:
                return ControlLevel.ACTIVE_ROUTINE
            return ControlLevel.AUTONOMOUS

    def can_run(self, level: ControlLevel, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if self._safety_latched or ts < self._safety_hold_until:
                return level == ControlLevel.SAFETY_REFLEX
            if ts < self._manual_lease_until:
                return level <= ControlLevel.MANUAL_OVERRIDE
            if level >= ControlLevel.ACTIVE_ROUTINE:
                if not self._enabled or self._mode == "manual_only":
                    return False
            if self._active_level is not None and level > self._active_level:
                return False
            return True

    def begin_slot(
        self,
        level: ControlLevel,
        owner: str,
        *,
        now: float | None = None,
    ) -> threading.Event | None:
        """Intenta reservar un slot L2 o L3. Devuelve cancel_event si fue concedido."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if not self.can_run(level, now=ts):
                return None
            if self._active_level is not None and level <= self._active_level:
                self._cancel_event.set()
            self._active_level = level
            self._active_owner = owner
            self._last_interrupt_reason = None
            evt = threading.Event()
            self._cancel_event = evt
            return evt

    def end_slot(self, owner: str) -> None:
        with self._lock:
            if self._active_owner == owner:
                self._active_level = None
                self._active_owner = None

    def snapshot(self, *, now: float | None = None) -> ArbitratorSnapshot:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            level = self.current_level(now=ts)
            manual_rem = max(0.0, self._manual_lease_until - ts)
            safety_rem = max(0.0, self._safety_hold_until - ts)
            return ArbitratorSnapshot(
                level=level,
                level_code=level.code,
                mode=self._mode,
                enabled=self._enabled,
                manual_lease_remaining_s=manual_rem,
                safety_hold_remaining_s=safety_rem,
                active_owner=self._active_owner,
                last_override_source=self._last_override_source,
                override_count=self._override_count,
            )
