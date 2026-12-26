#!/usr/bin/env python3
"""Restaura el firmware de producción (ej. v2381) en un Anki Cozmo 1.0 vía OTA.

Implementa fielmente el protocolo OTA de Anki (FirmwareUpdater::SendWriteMessages):
- Conecta sin depender de wait_for_robot() (compatible con FACTORY FIRMWARE 0xd2).
- Reintenta el handshake RESET hasta recibir Connect del robot.
- Corrige dos bugs de pycozmo 0.9.0 en SendThread:
  1) ACK duplicados reiniciando last_ack_time.
  2) Frame seq corrupto al enviar ráfagas de paquetes > 1024 B (_send_packets).
- Envía chunks de 1.024 B usando la ventana deslizante oficial de 8.192 B (0x2000,
  hasta 7 chunks en vuelo desde el inicio) y finaliza con chunk_id=0xFFFF.
- Decodifica los códigos firmados OTA::Result (-25..10) y los trazos DebugData
  del UpgradeController usando AnkiLogStringTables.json si está disponible.

Uso:
  python3 scripts/restore_firmware.py [ruta/a/cozmo.safe]
"""

from __future__ import annotations

import argparse
import json
import math
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

# Ventana deslizante oficial de FirmwareUpdater::SendWriteMessages (0x2000 bytes).
DEFAULT_WINDOW_BYTES = 8192
CHUNK_SIZE = 1024
EOF_CHUNK_ID = 0xFFFF

# Tabla oficial Anki::Cozmo::RobotInterface::OTA::Result (int8_t).
OTA_RESULT_NAMES: dict[int, str] = {
    -25: "ERR_READ_ERROR",
    -24: "ERR_READ_TIMEOUT",
    -23: "ERR_WRITE_ERROR",
    -22: "ERR_WRITE_TIMEOUT",
    -21: "ERR_ERASE_ERROR",
    -20: "ERR_ERASE_TIMEOUT",
    -10: "ERR_FACT_RESET",
    -8: "ERR_INCOMPATIBLE",
    -7: "ERR_RTIP_TIMEOUT",
    -6: "ERR_RTIP_NAK",
    -5: "ERR_I2SPI",
    -4: "ERR_BAD_ENC",
    -3: "ERR_BAD_DATA",
    -2: "ERR_BAD_ADDRESS",
    -1: "ERR_NO_MEM",
    0: "OKAY",
    1: "BUSY",
    2: "NOTHING_TO_DO",
    3: "OUT_OF_ORDER",
    4: "NOT_ENABLED",
    5: "NOT_ON_CHARGER",
    10: "SUCCESS",
}


def decode_ota_status(raw_status: int) -> tuple[int, str]:
    """Convierte el uint8 recibido por pycozmo a int8 OTA::Result y su nombre."""
    signed = raw_status - 256 if raw_status >= 128 else raw_status
    return signed, OTA_RESULT_NAMES.get(signed, f"UNKNOWN({signed})")


def verify_safe_file(safe_path: Path) -> dict[str, Any]:
    """Valida el encabezado JSON y el contenedor CZM0 de un archivo cozmo.safe."""
    if not safe_path.is_file():
        raise FileNotFoundError(f"Archivo .safe no encontrado: '{safe_path}'")
    with safe_path.open("rb") as fh:
        raw_sig = fh.read(CHUNK_SIZE).decode("utf-8").rstrip("\0")
        fh.seek(0x800)
        czm_hdr = fh.read(16)
    sig = json.loads(raw_sig)
    for required in ("version", "wifiSig", "rtipSig", "bodySig"):
        if required not in sig:
            raise ValueError(f"Archivo .safe inválido: falta campo '{required}'.")
    czm_magic = czm_hdr[8:12] if len(czm_hdr) >= 16 else b""
    czm_version = struct.unpack_from("<I", czm_hdr, 12)[0] if czm_magic == b"CZM0" else None
    sig["_czm0_version"] = czm_version
    return sig


def load_log_string_tables(safe_path: Path) -> tuple[dict[str, str], dict[str, list[Any]]]:
    """Carga AnkiLogStringTables.json si existe junto al árbol config/engine."""
    candidates = [
        safe_path.parent.parent / "AnkiLogStringTables.json",
        Path.home()
        / ".pycozmo"
        / "assets"
        / "cozmo_resources"
        / "config"
        / "engine"
        / "AnkiLogStringTables.json",
    ]
    for candidate in candidates:
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                return data.get("nameTable", {}), data.get("formatTable", {})
            except Exception:
                return {}, {}
    return {}, {}


def format_debug_data(
    name_id: int,
    format_id: int,
    args: list[Any],
    name_table: dict[str, str],
    format_table: dict[str, list[Any]],
) -> str:
    """Decodifica un paquete DebugData en texto legible para diagnóstico OTA."""
    name = name_table.get(str(name_id), f"id:{name_id}")
    fmt_entry = format_table.get(str(format_id))
    if not fmt_entry:
        return f"{name}: fmt={format_id} args={args}"
    fmt_str = str(fmt_entry[0])
    try:
        rendered = fmt_str % tuple(args) if args else fmt_str
    except Exception:
        rendered = f"{fmt_str} args={args}"
    return f"{name}: {rendered}"


def compute_window_send_count(
    file_size: int,
    bytes_sent: int,
    bytes_acked: int,
    window_bytes: int = DEFAULT_WINDOW_BYTES,
    chunk_size: int = CHUNK_SIZE,
) -> int:
    """Calcula cuántos chunks adicionales caben en la ventana deslizante oficial.

    Replica exactamente la condición de Anki FirmwareUpdater::SendWriteMessages:
        (bytes_acked + window_bytes) - (bytes_sent + next_chunk_len) >= 1
    """
    count = 0
    simulated_sent = bytes_sent
    while simulated_sent < file_size:
        next_len = min(chunk_size, file_size - simulated_sent)
        if (bytes_acked + window_bytes) - (simulated_sent + next_len) < 1:
            break
        simulated_sent += next_len
        count += 1
    return count


def patch_pycozmo_send_thread(send_thread: Any, max_frame_payload_size: int) -> None:
    """Corrige dos bugs de pycozmo 0.9.0 en SendThread sin alterar MTU ni protocolos.

    1. _fixed_ack: evita reiniciar last_ack_time en ACKs duplicados (previene freezes).
    2. _fixed_send_packets: al cerrar un frame lleno usa prev_seq (no el seq del
       paquete siguiente), crítico al enviar múltiples FirmwareUpdate de 1.027 B.
    """
    win = send_thread.window
    lock = send_thread.lock

    def _fixed_ack(seq: int, last_ack: int) -> None:
        now = time.perf_counter()
        with lock:
            before = win.expected_seq
            win.acknowledge(seq)
            send_thread.last_ack = last_ack
            if win.expected_seq != before or win.expected_seq == win.next_seq or send_thread.last_ack_time == 0:
                send_thread.last_ack_time = now

    def _fixed_send_packets(pkts: list[tuple[int, Any]], last_ack: int) -> None:
        to_frame: list[Any] = []
        frame_len = 0
        first_seq: int | None = None
        prev_seq: int | None = None
        for seq, pkt in pkts:
            pktlen = 4 + len(pkt)
            if to_frame and frame_len + pktlen >= max_frame_payload_size:
                assert first_seq is not None and prev_seq is not None
                send_thread._send_frame(to_frame, first_seq, prev_seq, last_ack)
                to_frame = []
                frame_len = 0
                first_seq = None
            if first_seq is None:
                first_seq = seq
            to_frame.append(pkt)
            frame_len += pktlen
            prev_seq = seq
        if to_frame:
            assert first_seq is not None and prev_seq is not None
            send_thread._send_frame(to_frame, first_seq, prev_seq, last_ack)

    send_thread.ack = _fixed_ack
    send_thread._send_packets = _fixed_send_packets


def patch_pycozmo_frame_decoder(frame_module: Any) -> None:
    """Hace tolerante Frame.from_reader frente a paquetes de firmwares antiguos (ej. v1299).

    En pycozmo 0.9.0, cuando un paquete antiguo dentro de un frame multipaquete falla al
    decodificarse (por cambio de tamaño en RobotState u otros eventos), Frame.from_reader
    deja `pkt` sin definir o rompe el `assert seq + 1 == pkt_seq`, descartando el frame
    completo (incluidos OTA::Ack 0xef y frame.ack) y bloqueando la ventana de recepción.
    Aquí reemplazamos cualquier paquete que falle por UnknownCommand/UnknownEvent para
    conservar la continuidad de `seq` y entregar 0xef sin interrupciones.
    """
    Frame = frame_module.Frame
    FrameType = frame_module.FrameType
    PacketType = frame_module.PacketType
    UnknownCommand = frame_module.UnknownCommand
    UnknownEvent = frame_module.UnknownEvent
    Ping = frame_module.Ping
    MIN_FRAME_SIZE = frame_module.MIN_FRAME_SIZE
    FRAME_ID = frame_module.FRAME_ID
    OOB_SEQ = frame_module.OOB_SEQ
    MAX_SEQ = frame_module.MAX_SEQ

    @classmethod  # type: ignore[misc]
    def _tolerant_from_reader(cls: Any, reader: Any) -> Any:
        if len(reader.buffer) < MIN_FRAME_SIZE:
            raise ValueError("Invalid frame.")
        if reader.buffer[:7] != FRAME_ID:
            raise ValueError("Invalid frame ID.")

        reader.seek_set(7)
        frame_type = FrameType(reader.read("B"))
        first_seq = (reader.read("H") - 1) % 0x10000
        seq = (reader.read("H") - 1) % 0x10000
        ack = (reader.read("H") - 1) % 0x10000
        pkts: list[Any] = []

        if frame_type in (FrameType.ENGINE, FrameType.ROBOT):
            pkt_seq = first_seq
            while reader.tell() < len(reader):
                pkt_type = PacketType(reader.read("B"))
                pkt_len = reader.read("H")
                pkt_start = reader.tell()
                expected_offset = pkt_start + pkt_len
                pkt = None
                try:
                    pkt = cls._decode_packet(pkt_type, pkt_len, reader)
                    if reader.tell() != expected_offset:
                        reader.seek_set(expected_offset)
                except Exception:
                    raw = bytes(reader.buffer[pkt_start:expected_offset])
                    reader.seek_set(expected_offset)
                    if pkt_type == PacketType.COMMAND and raw:
                        pkt = UnknownCommand(raw[0], raw[1:])
                    elif pkt_type == PacketType.EVENT and raw:
                        pkt = UnknownEvent(raw[0], raw[1:])
                if pkt is not None:
                    pkt.seq = pkt_seq
                    pkt.ack = ack
                    if not pkt.is_oob():
                        pkt_seq = (pkt_seq + 1) % MAX_SEQ
                    pkts.append(pkt)
                elif pkt_type in (PacketType.COMMAND, PacketType.CONNECT, PacketType.DISCONNECT):
                    pkt_seq = (pkt_seq + 1) % MAX_SEQ
        elif frame_type == FrameType.PING:
            pkts.append(Ping.from_reader(reader))
        elif frame_type == FrameType.ENGINE_ACT:
            pkt_seq = first_seq
            pkt_type = PacketType.COMMAND
            pkt_start = reader.tell()
            pkt_len = len(reader) - pkt_start
            try:
                pkt = cls._decode_packet(pkt_type, pkt_len, reader)
            except Exception:
                raw = bytes(reader.buffer[pkt_start:])
                pkt = UnknownCommand(raw[0], raw[1:]) if raw else None
            if pkt is not None:
                pkt.seq = pkt_seq
                pkt.ack = ack
                pkts.append(pkt)
        elif frame_type in (FrameType.RESET, FrameType.FIN):
            pass
        else:
            raise NotImplementedError(f"Unexpected frame type {frame_type}.")

        return cls(frame_type, first_seq, seq, ack, pkts)

    Frame.from_reader = _tolerant_from_reader


def restore_firmware(
    safe_path: Path,
    window_bytes: int = DEFAULT_WINDOW_BYTES,
    chunk_delay_s: float = 0.015,
    first_ack_timeout_s: float = 25.0,
    ack_timeout_s: float = 10.0,
    eof_timeout_s: float = 30.0,
    wait_reboot_s: float = 15.0,
    verbose: bool = False,
) -> int:
    try:
        import pycozmo
        from pycozmo.protocol_base import UnknownCommand
    except ImportError:
        print("Error: 'pycozmo' no está instalado en este entorno.", file=sys.stderr)
        return 1

    sig = verify_safe_file(safe_path)
    firmware_bytes = safe_path.read_bytes()
    total_bytes = len(firmware_bytes)
    total_chunks = math.ceil(total_bytes / CHUNK_SIZE)
    czm_ver = sig.get("_czm0_version")
    print(
        f"Imagen verificada: Firmware v{sig['version']} "
        f"(CZM0 v{czm_ver}, {total_bytes} bytes / {total_chunks} chunks, ventana={window_bytes} B).",
        flush=True,
    )

    name_table, format_table = load_log_string_tables(safe_path)

    connected_evt = threading.Event()
    ack_evt = threading.Event()
    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "chunk_id": -1,
        "status_raw": -1,
        "status_signed": -1,
        "status_name": "NONE",
        "byte_count": 0,
        "ack_count": 0,
        "factory_fw_version": None,
        "current_fw_version": None,
    }

    pycozmo.setup_basic_logging(
        protocol_log_level="DEBUG" if verbose else "INFO",
        robot_log_level="INFO",
    )
    patch_pycozmo_frame_decoder(pycozmo.frame)
    cli = pycozmo.Client(
        auto_initialize=False,
        enable_animations=False,
        enable_procedural_face=False,
    )
    st = cli.conn.send_thread
    patch_pycozmo_send_thread(st, pycozmo.conn.MAX_FRAME_PAYLOAD_SIZE)

    def _on_connect(_cli: Any, _pkt: Any) -> None:
        connected_evt.set()
        print("Handshake Connect recibido desde Cozmo.", flush=True)

    def _on_fw_sig(_cli: Any, pkt: Any) -> None:
        try:
            info = json.loads(pkt.signature)
            ver = info.get("version")
            with state_lock:
                state["current_fw_version"] = ver
            print(f"Cozmo reportó FirmwareSignature (0xee): v{ver}", flush=True)
        except Exception:
            print(f"Cozmo reportó FirmwareSignature (0xee): {pkt.signature!r}", flush=True)

    def _on_unknown(_cli: Any, pkt: Any) -> None:
        if pkt.id == 0xD2 and len(pkt.data) >= 4:
            fw_hex = struct.unpack_from("<I", pkt.data, 0)[0]
            with state_lock:
                state["factory_fw_version"] = f"{fw_hex:x}"
            print(
                f"Cozmo reportó factoryFirmwareVersion (0xd2): WiFi-V=0x{fw_hex:x} (len={len(pkt.data)} B)",
                flush=True,
            )
        elif verbose:
            print(f"UnknownCommand recibido: id=0x{pkt.id:02x} len={len(pkt.data)}", flush=True)

    def _on_debug(_cli: Any, pkt: Any) -> None:
        text = format_debug_data(pkt.name_id, pkt.format_id, list(pkt.args), name_table, format_table)
        if verbose or any(
            kw in text.lower()
            for kw in ("upgrade", "flash", "ota", "reboot", "clad", "wifi.update", "rtip", "error")
        ):
            print(f"[Cozmo Debug] {text}", flush=True)

    def _on_result(_cli: Any, pkt: Any) -> None:
        signed, name = decode_ota_status(int(pkt.status))
        with state_lock:
            state["chunk_id"] = int(pkt.chunk_id)
            state["status_raw"] = int(pkt.status)
            state["status_signed"] = signed
            state["status_name"] = name
            state["byte_count"] = int(pkt.byte_count)
            state["ack_count"] += 1
        if verbose or signed not in (0, 10):
            print(
                f"[OTA Ack] chunk={pkt.chunk_id} bytes={pkt.byte_count} status={signed} ({name})",
                flush=True,
            )
        ack_evt.set()

    cli.conn.add_handler(pycozmo.protocol_encoder.Connect, _on_connect)
    cli.add_handler(pycozmo.protocol_encoder.FirmwareSignature, _on_fw_sig)
    cli.add_handler(UnknownCommand, _on_unknown)
    cli.add_handler(pycozmo.protocol_encoder.DebugData, _on_debug)
    cli.add_handler(pycozmo.protocol_encoder.FirmwareUpdateResult, _on_result)

    cli.start()
    try:
        # Reintentar RESET hasta confirmar estado CONNECTED (evita pérdida silenciosa del UDP inicial).
        connected = False
        for attempt in range(1, 9):
            cli.connect()
            if connected_evt.wait(timeout=1.0):
                connected = True
                break
            print(f"Esperando handshake Connect de Cozmo (intento {attempt}/8)...", flush=True)
        if not connected:
            raise TimeoutError(
                "No se recibió Connect desde Cozmo (172.31.1.1:5551). "
                "Verifica que wlan0 esté conectado a Cozmo_44D354 y Cozmo esté encendido en su base."
            )

        # Dar margen breve para recibir HardwareInfo / 0xd2 / 0xee.
        time.sleep(0.5)

        # En ReliableTransport de Anki (y en FACTORY FIRMWARE 857b166), el wire seq=1
        # corresponde al handshake Connect. SendWindow de pycozmo es base-0 y Frame suma +1
        # al serializar, por lo que iniciar en (1, 1) hace que el primer paquete confiable
        # (chunk 0) salga directamente con wire seq=2 y sin paquetes fantasmas en ventana.
        with st.lock:
            if st.window.next_seq == 0:
                st.window.expected_seq = 1
                st.window.next_seq = 1

        bytes_sent = 0
        chunk_idx = 0

        def _send_chunk(idx: int, offset: int) -> int:
            raw = firmware_bytes[offset : offset + CHUNK_SIZE]
            actual_len = len(raw)
            if actual_len < CHUNK_SIZE:
                raw = raw.ljust(CHUNK_SIZE, b"\0")
            pkt = pycozmo.protocol_encoder.FirmwareUpdate(chunk_id=idx, data=raw)
            cli.conn.send(pkt)
            return actual_len

        def _check_ack_error() -> None:
            with state_lock:
                signed = state["status_signed"]
                name = state["status_name"]
                cid = state["chunk_id"]
                bc = state["byte_count"]
            if signed not in (-1, 0, 10):
                hint = ""
                if signed == -8:
                    hint = (
                        " Sugerencia: si estás en FACTORY FIRMWARE 857b166, prueba primero "
                        "firmware_1299/cozmo.safe (CZM0 v1) y luego firmware/cozmo.safe (v2381)."
                    )
                elif signed == 5:
                    hint = " Coloca a Cozmo firmemente sobre su base de carga conectada a USB."
                raise RuntimeError(
                    f"Cozmo rechazó la actualización en chunk={cid} (bytes={bc}): "
                    f"status={signed} ({name}).{hint}"
                )

        print("Iniciando OTA: enviando chunk 0 (borrado de flash SPI en Cozmo)...", flush=True)
        ack_evt.clear()
        bytes_sent += _send_chunk(0, 0)
        chunk_idx = 1
        if not ack_evt.wait(timeout=first_ack_timeout_s):
            with state_lock:
                snap = dict(state)
            with st.lock:
                win_info = (st.window.expected_seq, st.window.next_seq)
            raise TimeoutError(
                f"Sin respuesta OTA::Ack (0xef) tras chunk 0 en {first_ack_timeout_s:.1f} s "
                f"(ventana_udp={win_info}, estado={snap})."
            )
        ack_evt.clear()
        _check_ack_error()
        with state_lock:
            print(
                f"Chunk 0 confirmado (flash lista): bytes={state['byte_count']} status={state['status_signed']} ({state['status_name']})",
                flush=True,
            )

        print(f"Transfiriendo firmware con ventana deslizante de {window_bytes} B...", flush=True)
        last_reported_pct = 0
        got_first_ack = True

        while bytes_sent < total_bytes:
            with state_lock:
                bytes_acked = int(state["byte_count"])
                acks_before = int(state["ack_count"])
            _check_ack_error()

            to_send = compute_window_send_count(
                file_size=total_bytes,
                bytes_sent=bytes_sent,
                bytes_acked=bytes_acked,
                window_bytes=window_bytes,
                chunk_size=CHUNK_SIZE,
            )

            if to_send > 0:
                ack_evt.clear()
                for _ in range(to_send):
                    sent_len = _send_chunk(chunk_idx, bytes_sent)
                    bytes_sent += sent_len
                    chunk_idx += 1
                    if chunk_delay_s > 0:
                        time.sleep(chunk_delay_s)

            pct = min(100, int(round((bytes_sent / total_bytes) * 100)))
            if pct >= last_reported_pct + 10 or bytes_sent >= total_bytes:
                last_reported_pct = pct
                print(
                    f"Progreso envío: {chunk_idx}/{total_chunks} chunks ({pct}%) "
                    f"| enviados={bytes_sent} B | confirmados={bytes_acked} B",
                    flush=True,
                )

            if bytes_sent >= total_bytes:
                break

            with state_lock:
                if int(state["ack_count"]) > acks_before:
                    got_first_ack = True
                    continue

            wait_s = first_ack_timeout_s if not got_first_ack else ack_timeout_s
            if not ack_evt.wait(timeout=wait_s):
                with state_lock:
                    snap = dict(state)
                with st.lock:
                    win_info = (st.window.expected_seq, st.window.next_seq)
                raise TimeoutError(
                    f"Sin respuesta OTA::Ack (0xef) en {wait_s:.1f} s "
                    f"(enviados={bytes_sent} B / chunks={chunk_idx}, ventana_udp={win_info}, "
                    f"estado={snap}). Verifica MTU 1500 en wlan0 y que Cozmo esté sobre su base."
                )
            ack_evt.clear()
            got_first_ack = True
            _check_ack_error()

        # SubState 3 (SendFlashEOF): drenar todos los OTA::Ack de los chunks en vuelo
        # hasta que no lleguen más ACKs por 1.2 s, antes de enviar 0xFFFF.
        while ack_evt.wait(timeout=1.2 if got_first_ack else first_ack_timeout_s):
            ack_evt.clear()
            got_first_ack = True
            _check_ack_error()
        if not got_first_ack:
            with state_lock:
                snap = dict(state)
            with st.lock:
                win_info = (st.window.expected_seq, st.window.next_seq)
            raise TimeoutError(
                f"Sin respuesta OTA::Ack (0xef) antes de 0xFFFF "
                f"(enviados={bytes_sent} B / chunks={chunk_idx}, ventana_udp={win_info}, estado={snap})."
            )
        with state_lock:
            print(
                f"Chunks en vuelo drenados: confirmados={state['byte_count']} B | último chunk_id={state['chunk_id']}",
                flush=True,
            )

        print("Enviando paquete de cierre OTA (chunk_id=0xFFFF)...", flush=True)
        ack_evt.clear()
        cli.conn.send(pycozmo.protocol_encoder.FirmwareUpdate(chunk_id=EOF_CHUNK_ID, data=b"\0" * CHUNK_SIZE))

        deadline = time.monotonic() + eof_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with state_lock:
                    snap = dict(state)
                raise TimeoutError(f"Tiempo agotado esperando status=10 (SUCCESS) tras 0xFFFF: {snap}")
            if ack_evt.wait(timeout=min(remaining, 1.0)):
                ack_evt.clear()
                _check_ack_error()
                with state_lock:
                    if state["status_signed"] == 10:
                        break

        print("Firmware aplicado con éxito (status=10 / SUCCESS). Esperando que Cozmo reinicie por sí solo...", flush=True)
        # Dejar de transmitir paquetes nuevos (sin enviar Disconnect) y observar trazas finales 3 s.
        st.disconnected = True
        time.sleep(3.0)
    finally:
        try:
            st.disconnected = True
            cli.stop()
        except Exception:
            pass

    if wait_reboot_s > 0:
        print(f"Esperando reinicio completo de Cozmo ({wait_reboot_s:.0f} s)...", flush=True)
        time.sleep(wait_reboot_s)
    print("Restauración completada.", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Restaura firmware .safe en Anki Cozmo 1.0 vía OTA (compatible con FACTORY FIRMWARE)."
    )
    parser.add_argument(
        "safe_file",
        nargs="?",
        default=str(
            Path.home()
            / ".pycozmo"
            / "assets"
            / "cozmo_resources"
            / "config"
            / "engine"
            / "firmware"
            / "cozmo.safe"
        ),
        help="Ruta al archivo cozmo.safe (por defecto ~/.pycozmo/.../firmware/cozmo.safe).",
    )
    parser.add_argument(
        "--window-bytes",
        type=int,
        default=DEFAULT_WINDOW_BYTES,
        help="Tamaño de la ventana deslizante OTA en bytes (por defecto 8192).",
    )
    parser.add_argument(
        "--chunk-delay-ms",
        type=float,
        default=15.0,
        help="Pausa en milisegundos entre chunks dentro de una ráfaga (por defecto 15 ms).",
    )
    parser.add_argument(
        "--wait-reboot",
        type=float,
        default=15.0,
        help="Segundos de espera tras status=10 para que Cozmo reinicie (por defecto 15 s).",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Muestra todos los paquetes y trazos DebugData.")
    args = parser.parse_args(argv)
    try:
        return restore_firmware(
            safe_path=Path(args.safe_file).expanduser(),
            window_bytes=max(CHUNK_SIZE * 2, args.window_bytes),
            chunk_delay_s=max(0.0, args.chunk_delay_ms / 1000.0),
            wait_reboot_s=max(0.0, args.wait_reboot),
            verbose=bool(args.verbose),
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
