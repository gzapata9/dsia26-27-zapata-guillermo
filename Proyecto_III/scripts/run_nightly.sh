#!/usr/bin/env bash
# Plan nocturno por estación (alternativa local a GitHub Actions).
# crontab (02:17 hora de Washington = 08:17 en España en invierno):
#   17 8 * * * /ruta/al/repo/Proyecto_III/scripts/run_nightly.sh >> /tmp/bikedemand_nightly.log 2>&1
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"
if [ -f "$REPO/.venv/bin/activate" ]; then source "$REPO/.venv/bin/activate"; fi
python -m bikedemand --output-dir "${OUTPUT_DIR:-$REPO/outputs}" nightly \
  && echo "$(date -u +%FT%TZ) nightly OK -> $REPO/live/briefing.md"
