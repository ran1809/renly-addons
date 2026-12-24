#!/usr/bin/env bash
# HA writes the add-on options to /data/options.json; detector.py reads them.
echo "[renly-register] starting detector..."
exec python3 /detector.py
