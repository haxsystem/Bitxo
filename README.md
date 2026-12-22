# Bitxo — Rescate Open-Source para Anki Cozmo 1.0 + Raspberry Pi 3B

> **Devolviendo vida autónoma a un robot descontinuado (Anki Cozmo 1.0 `M/N: 000-00048`) usando una Raspberry Pi 3B v1.2, sin depender de la app oficial ni de un teléfono móvil.**

Bitxo transforma una Raspberry Pi 3B en el cerebro dedicado de **Anki Cozmo 1.0** vía `PyCozmo`: aporta navegación segura anticaídas de 4 capas, mapa espacial 2D en vivo, expresiones OLED procedurales con personalidad irónica, panel web en tiempo real sobre `WebSocket` y una arquitectura extensible hacia un **compañero autónomo de escritorio** orientado a reducir la ansiedad durante jornadas largas de trabajo.

---

## ¿Por qué existe Bitxo?

Anki Cozmo 1.0 cuenta con un hardware extraordinariamente expresivo (pantalla OLED `128×32`, cabeza y brazo articulados, cámara `320×240`, sensor IR de borde, odometría e IMU), pero quedó atado a una aplicación móvil descontinuada y a un detector de abismos que fallaba con frecuencia sobre escritorios reales.

Bitxo rescata ese hardware respetando sus límites físicos reales:
- **Zero-dependency móvil:** la Raspberry Pi mantiene `eth0` (LAN/internet) y `wlan0` (red Wi-Fi directa de Cozmo) en paralelo.
- **Estabilidad de red probada (+14 horas continuas):** incluye correcciones específicas para el enlace UDP sobre ESP8266 (`MTU 576`) de `PyCozmo 0.9.0` (evitando fragmentación IP, off-by-one en secuencias ARQ, bloqueo por ACK duplicados y desconexiones `COZMO 01`).
- **Anticaídas real para escritorios difíciles:** calibración adaptativa del único canal IR físico de Cozmo 1.0 (`cliff_data_raw[0]`), freno reflejo en hilo prioritario, retroceso recto seguro y geocerca 2D con regla de escape inteligente.
- **OLED rápido en CPU modesta:** render vectorial NumPy (`128×64` → `128×32`) con caché de frames y caché LRU de compresión RLE (`~6 ms` en frío → `~0,03 ms` en caliente sobre Raspberry Pi 3B).
- **100% configurable y bilingüe (`es-419` / `en-US`):** parámetros, expresiones OLED, perfiles de superficie y diccionario `LSCh` persistidos en `SQLite` (`WAL`) con migraciones idempotentes.

---

## Estado Actual (`main` — Etapas 1 y 2 Completadas)

- **Núcleo de seguridad y control (`src/bitxo/robot/`):**
  - `CliffSafetyGuardian` + `SpatialGuardMap`: calibración IR adaptativa, detección de levantamiento por flags reales del firmware (`RobotStatusFlag`), geocerca 2D y prohibición de retroceso a ciegas sobre zonas no validadas.
  - `OledExpressionEngine`: 11 expresiones irónicas/expresivas en `SQLite` (`neutral`, `sarcastic`, `side_eye`, `suspicious`, `unimpressed`, `amused`, `cliff_panic`, `dramatic_battery`, `thinking`, `listening_sign`, `sleepy`), parpadeo y caché de frames.
  - `PyCozmoTransport` + `BitxoRobotClient`: control continuo *Hold-to-Drive* con *dead-man lease*, watchdog de telemetría, codificador de cámara en hilo dedicado, control automático de LED IR con histéresis y caché RLE LRU.
- **Panel Web en tiempo real (`src/bitxo/web/`):**
  - `FastAPI` + `WebSocket` con contrato versionado (`v1.0`), backpressure acotado por suscriptor, cámara en vivo `320×240`, mapa espacial 2D HiDPI en `<canvas>`, control D-Pad y teclado (`W/A/S/D`, flechas, `Espacio`), sliders de cabeza/brazo, selector instantáneo de gestos OLED (coalescencia *último gesto gana*), calibración de mesa desde el navegador y token opcional `BITXO_ACCESS_TOKEN`.
- **Persistencia e i18n (`src/bitxo/db/`, `src/bitxo/i18n/`):**
  - `SQLite` en modo `WAL` con caché en lectura para lazos de alta frecuencia.
  - Catálogos completos `es-419` (canónico) y `en-US` verificados por pruebas de paridad.

---

## Hoja de Ruta (Próximas Etapas)

1. **Etapa 3 — Compañero Autónomo Anti-Ansiedad (Determinista + No Determinista):**
   - Árbitro de control con toma de control manual instantánea desde el panel web.
   - Dinámica híbrida en tiempo real: capa determinista local (micro-vida, pausas de respiración guiada OLED, descansos visuales, mini-juegos rápidos de escritorio) + capa no determinista (personalidad irónica cálida con selector adaptativo y `gemini-2.5-flash` / OpenAI).
   - Registro estructurado de telemetría y episodios en `SQLite` para mejorar ambas capas con retroalimentación real.
2. **Etapa 4 — Visión Social y Lengua de Señas (`LSCh`):**
   - Reconocimiento facial con nombre real (`OpenCV YuNet + SFace`).
   - Interpretación de señas en **Lengua de Señas Chilena (`LSCh`)** (`MediaPipe` local + `gemini-2.5-flash`) y voz local (`Piper TTS` + SFX).
3. **Etapa 5 — Acceso Remoto Seguro:**
   - Exposición segura desde internet mediante túnel cifrado (`Tailscale` o `Cloudflare Tunnel` + `wss://` + token ACL, sin abrir puertos).

---

## Puesta en Marcha en Raspberry Pi 3B v1.2

### 1. Requisitos de hardware y sistema
- **Anki Cozmo 1.0 (`M/N: 000-00048`)** con base de carga.
- **Raspberry Pi 3B v1.2** con fuente estable de `5 V / 2.5 A` (evitar cables finos que causen *under-voltage*).
- **Raspberry Pi OS Lite (64-bit / `aarch64`)**, Bookworm o superior.
- Cable Ethernet en **`eth0`** (LAN, SSH e internet) y **`wlan0`** libre para el Wi-Fi de Cozmo.

### 2. Instalación
```bash
git clone <URL_DEL_REPOSITORIO> Bitxo
cd Bitxo
chmod +x scripts/setup_pi.sh scripts/setup_network.sh scripts/check_cozmo.py
./scripts/setup_pi.sh
```

### 3. Red dual (`eth0` + `wlan0` hacia Cozmo)
1. Coloca a Cozmo en su base de carga y sube/baja su brazo para ver su **SSID** y **clave Wi-Fi** en su pantalla OLED.
2. Configura `NetworkManager`:
```bash
sudo ./scripts/setup_network.sh --ssid Cozmo_XXXXXX --password TU_CLAVE
```
Esto configura `ipv4.never-default yes` y desactiva el ahorro de energía Wi-Fi en `wlan0` para mantener el enlace UDP estable sin perder internet por `eth0`.

### 4. Diagnóstico inicial (sin mover orugas)
```bash
source .venv/bin/activate
bitxo-check --profile "mi_escritorio"
```
Valida conexión `PyCozmo`, batería, pose, sensor IR, calibración de la superficie y secuencia de expresiones OLED. Para probar el freno físico anticaídas (opt-in, con mano detrás del borde):
```bash
bitxo-check --profile "mi_escritorio" --test-cliff-stop
```

### 5. Iniciar el Panel Web en tiempo real
```bash
source .venv/bin/activate
bitxo-web --host 0.0.0.0 --port 8080
```
Abre en tu navegador en la misma red:
- `http://<IP_DE_TU_PI>:8080` *(o `http://bitxo.local:8080`)*

Si defines `BITXO_ACCESS_TOKEN=mi_token` en `.env`, agrega `?token=mi_token` a la URL.

### Vista previa local del motor OLED (sin Cozmo)
```bash
PYTHONPATH=src python3 scripts/check_cozmo.py --preview-oled-ascii
```

---

## Pruebas Automatizadas

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
