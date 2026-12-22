#!/usr/bin/env bash
# Instala dependencias base de Fase 1 para Bitxo en Raspberry Pi 3B v1.2 (RPi OS Lite 64-bit).

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="$(uname -m)"

echo "==> Directorio del proyecto: ${PROJECT_DIR}"
echo "==> Arquitectura detectada: ${ARCH}"

if [[ "${ARCH}" != "aarch64" ]]; then
  echo "ADVERTENCIA: se detectó '${ARCH}'. Para Fase 4 (MediaPipe LSCh) se recomienda Raspberry Pi OS 64-bit (aarch64)." >&2
fi

if command -v apt-get >/dev/null 2>&1; then
  echo "==> Instalando paquetes de sistema base..."
  sudo apt-get update
  sudo apt-get install -y \
    python3 \
    python3-venv \
    python3-pip \
    libopenjp2-7 \
    libtiff6 \
    libatlas-base-dev || sudo apt-get install -y \
    python3 \
    python3-venv \
    python3-pip \
    libopenjp2-7
fi

cd "${PROJECT_DIR}"

if [[ ! -d ".venv" ]]; then
  echo "==> Creando entorno virtual .venv..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo "==> Actualizando pip e instalando Bitxo (Fase 1 + Panel Web Fase 2)..."
python -m pip install --upgrade pip
python -m pip install -e ".[web]"

if command -v pycozmo_resources.py >/dev/null 2>&1; then
  echo "==> Descargando recursos oficiales requeridos por PyCozmo..."
  pycozmo_resources.py download
else
  echo "Advertencia: no se encontró pycozmo_resources.py en PATH; ejecútalo manualmente tras activar .venv." >&2
fi

if [[ ! -f ".env" && -f ".env.example" ]]; then
  cp .env.example .env
  echo "==> Archivo .env creado desde .env.example (recuerda agregar GEMINI_API_KEY en Fase 4)."
fi

echo "==> Ejecutando suite de pruebas unitarias..."
PYTHONPATH=src python -m unittest discover -s tests -v

echo "==> Instalación de Fase 1 finalizada. Prueba ahora: source .venv/bin/activate && bitxo-check"
