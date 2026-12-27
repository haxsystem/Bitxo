#!/usr/bin/env bash
# Instala y habilita bitxo.service en systemd para operación autónoma headless
# (arranca automáticamente con la Raspberry Pi sin requerir SSH ni panel web abierto).

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: ejecuta este instalador con sudo." >&2
  exit 1
fi

RUN_USER="${SUDO_USER:-hax}"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_BIN="${PROJECT_DIR}/.venv/bin/bitxo-web"
SERVICE_PATH="/etc/systemd/system/bitxo.service"

if [[ ! -x "${VENV_BIN}" ]]; then
  echo "Error: no se encontró '${VENV_BIN}'. Ejecuta scripts/setup_pi.sh primero." >&2
  exit 1
fi

echo "==> Instalando servicio systemd '${SERVICE_PATH}' para usuario '${RUN_USER}' en '${PROJECT_DIR}'..."

cat > "${SERVICE_PATH}" <<EOF
[Unit]
Description=Bitxo Autonomous Companion & Web Console (Anki Cozmo 1.0)
After=network-online.target NetworkManager.service
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${VENV_BIN} --host 0.0.0.0 --port 8080 --no-auto-connect
Restart=always
RestartSec=3
StandardOutput=append:${PROJECT_DIR}/data/bitxo-web.log
StandardError=append:${PROJECT_DIR}/data/bitxo-web.log

[Install]
WantedBy=multi-user.target
EOF

chmod 644 "${SERVICE_PATH}"
systemctl daemon-reload
systemctl enable bitxo.service

echo "==> Servicio bitxo.service habilitado. Para iniciarlo ahora:"
echo "    sudo systemctl restart bitxo.service && sudo systemctl status bitxo.service --no-pager"
