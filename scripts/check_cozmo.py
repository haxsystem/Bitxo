#!/usr/bin/env python3
"""Lanzador directo del diagnóstico inicial de Fase 1 para Bitxo."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from bitxo.cli.check_cozmo import main

if __name__ == "__main__":
    raise SystemExit(main())
