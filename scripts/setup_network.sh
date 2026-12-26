#!/usr/bin/env bash
# Configura red dual en Raspberry Pi 3B (NetworkManager):
# - eth0: acceso principal a router, LAN e internet (ruta por defecto).
# - wlan0: dedicado al Wi-Fi de Cozmo (sin ruta por defecto a internet).

set -euo pipefail

usage() {
  cat <<'EOF'
Uso:
  sudo scripts/setup_network.sh --ssid <COZMO_SSID> --password <COZMO_PASSWORD> [--bssid <MAC>] [--profile bitxo-cozmo]

Ejemplo:
  sudo scripts/setup_network.sh --ssid Cozmo_123456 --password mypassword123 --bssid 5E:CF:7F:F0:C6:B1

Notas:
  - Requiere Raspberry Pi OS Bookworm o superior con NetworkManager (nmcli).
  - Para ver el SSID y clave de Cozmo: colócalo en su cargador y sube/baja su brazo.
EOF
}

COZMO_SSID=""
COZMO_PASS=""
COZMO_BSSID=""
PROFILE_NAME="bitxo-cozmo"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ssid)
      COZMO_SSID="${2:-}"
      shift 2
      ;;
    --password)
      COZMO_PASS="${2:-}"
      shift 2
      ;;
    --bssid)
      COZMO_BSSID="${2:-}"
      shift 2
      ;;
    --profile)
      PROFILE_NAME="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: opción desconocida '$1'" >&2
      usage
      exit 1
      ;;
  esac
done

if [[ -z "$COZMO_SSID" || -z "$COZMO_PASS" ]]; then
  echo "Error: debes indicar --ssid y --password." >&2
  usage
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: ejecuta este script con sudo." >&2
  exit 1
fi

if ! command -v nmcli >/dev/null 2>&1; then
  echo "Error: no se encontró 'nmcli' (NetworkManager). Verifica Raspberry Pi OS Bookworm+." >&2
  exit 1
fi

if ! nmcli -t -f DEVICE device status | grep -q "^eth0$"; then
  echo "Advertencia: no se detectó interfaz eth0. Confirma que el cable Ethernet esté conectado." >&2
fi

if ! nmcli -t -f DEVICE device status | grep -q "^wlan0$"; then
  echo "Error: no se detectó interfaz Wi-Fi wlan0." >&2
  exit 1
fi

echo "==> Configurando perfil NetworkManager '${PROFILE_NAME}' para '${COZMO_SSID}' en wlan0..."

if nmcli -t -f NAME connection show | grep -Fxq "${PROFILE_NAME}"; then
  nmcli connection modify "${PROFILE_NAME}" \
    connection.interface-name wlan0 \
    802-11-wireless.ssid "${COZMO_SSID}" \
    wifi-sec.key-mgmt wpa-psk \
    wifi-sec.psk "${COZMO_PASS}"
else
  nmcli connection add type wifi \
    ifname wlan0 \
    con-name "${PROFILE_NAME}" \
    ssid "${COZMO_SSID}" \
    wifi-sec.key-mgmt wpa-psk \
    wifi-sec.psk "${COZMO_PASS}"
fi

# Regla crítica:
# - IPv4 estática 172.31.1.10/24: evita el servidor DHCP lento/inestable del ESP8266 de Cozmo
#   (que suele agotar timeouts de 45 s con 'ip-config-unavailable'); Cozmo siempre vive en 172.31.1.1.
# - wlan0 NUNCA toma la ruta por defecto (preserva internet vía eth0).
# - WPA2-PSK puro (proto rsn, pairwise ccmp, group tkip ccmp, pmf 1): evita ASSOC-REJECT status_code=16
#   en el ESP8266 de Cozmo (no soporta WPA3/SAE/FT-PSK/PMF).
# - Fijar BSSID desactiva bgscan en NetworkManager (elimina escaneos de canal cada 30 s en BCM43438).
# - wifi.cloned-mac-address permanent evita MAC aleatoria que agota el pool del AP de Cozmo.
# - wifi.powersave 2 desactiva ahorro de energía en BCM43438 (evita cortes de >5 s / COZMO 01).
# - 802-11-wireless.mtu 1500 ignora el MTU 576 para que OutputAudio (744 B) y OTA (1024 B) no se pierdan.
if [[ -z "${COZMO_BSSID}" ]]; then
  COZMO_BSSID="$(nmcli -t -f BSSID,SSID dev wifi list ifname wlan0 2>/dev/null | awk -F: -v s="${COZMO_SSID}" '$NF==s {print $1":"$2":"$3":"$4":"$5":"$6; exit}' || true)"
fi

NM_ARGS=(
  ipv4.method manual
  ipv4.addresses 172.31.1.10/24
  ipv4.gateway ""
  ipv4.dns ""
  ipv4.never-default yes
  ipv4.ignore-auto-dns yes
  ipv6.method disabled
  wifi-sec.proto rsn
  wifi-sec.pairwise ccmp
  wifi-sec.group "tkip ccmp"
  wifi-sec.pmf 1
  802-11-wireless.cloned-mac-address permanent
  802-11-wireless.mtu 1500
  802-11-wireless.powersave 2
  connection.autoconnect yes
  connection.autoconnect-retries 0
  connection.autoconnect-priority 100
)
if [[ -n "${COZMO_BSSID}" ]]; then
  echo "==> Fijando BSSID '${COZMO_BSSID}' para desactivar bgscan en wlan0..."
  NM_ARGS+=(802-11-wireless.bssid "${COZMO_BSSID}")
fi

nmcli connection modify "${PROFILE_NAME}" "${NM_ARGS[@]}"

if command -v iw >/dev/null 2>&1; then
  iw dev wlan0 set power_save off 2>/dev/null || true
fi

# Desactiva autoconnect en otros perfiles Wi-Fi de wlan0 (eth0 mantiene internet) para evitar saltos de red.
while IFS=: read -r conn_name conn_type; do
  if [[ "${conn_type}" == "802-11-wireless" && "${conn_name}" != "${PROFILE_NAME}" ]]; then
    echo "==> Desactivando autoconnect en otro perfil Wi-Fi ('${conn_name}') para dedicar wlan0 a Cozmo..."
    nmcli connection modify "${conn_name}" connection.autoconnect no || true
  fi
done < <(nmcli -t -f NAME,TYPE connection show)

echo "==> Refrescando escaneo Wi-Fi en wlan0..."
nmcli dev wifi rescan ifname wlan0 2>/dev/null || true

echo "==> Perfil '${PROFILE_NAME}' guardado. Intentando activar conexión (si Cozmo está encendido)..."
if nmcli connection up "${PROFILE_NAME}"; then
  echo "==> Conectado a '${COZMO_SSID}' por wlan0."
else
  echo "Advertencia: no se pudo activar ahora (enciende Cozmo en su base y volverá a conectarse automáticamente)."
fi

echo "==> Tabla de rutas actual (verifica que 'default' salga por eth0):"
ip route show
