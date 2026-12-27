#!/usr/bin/env bash
# HA writes the add-on options to /data/options.json; the scripts read them.
if python3 -c "import json,sys; sys.exit(0 if json.load(open('/data/options.json')).get('run_calibration') else 1)" 2>/dev/null; then
  echo "[renly-register] running cash calibration..."
  exec python3 /calibrate.py
fi
echo "[renly-register] starting detector..."
exec python3 /detector.py
