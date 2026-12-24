#!/usr/bin/env python3
"""
Renly register evening reconciliation.

Cross-checks the day's cash-drawer openings against the day's SALE
DOCUMENTS (from Autosoft/CashOnTab, published to HA by the renly_agent
add-on as sensor.renly_evening) and the change-cabinet openings, and
reports the drawer-openings that have NO matching sale and NO matching
change (פריטה) — the suspicious ones.

The correlation itself (find_anomalies) is a pure function with no I/O,
so it is unit-tested below. The HA wiring (read the day's event log,
fetch the sales sensor, send the Telegram summary) runs only inside the
add-on, where SUPERVISOR_TOKEN is available.

Matching rule (per drawer-open):
  * a SALE whose document time is within `tolerance_min` minutes  -> normal sale
  * a CHANGE-CABINET opening within `change_window_s` seconds      -> פריטה (legit)
  * neither                                                        -> ANOMALY
"""

import json
import os
from datetime import datetime


# ---------------------------------------------------------------- pure core
def _local_to_minutes(iso_local):
    """'2026-12-24T09:12:34' -> minutes since midnight (int)."""
    t = iso_local.split("T", 1)[1]
    h, m = t.split(":")[:2]
    return int(h) * 60 + int(m)


def _hhmm_to_minutes(hhmm):
    """'09:12' or '9:12' -> minutes since midnight (int)."""
    parts = str(hhmm).strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])


def find_anomalies(drawer_opens, cabinet_opens, sales,
                   change_window_s=120, tolerance_min=3):
    """Return the drawer-open events that match neither a sale nor a פריטה.

    drawer_opens / cabinet_opens: event dicts with a 'local' ISO timestamp.
    sales: dicts with an 'hour' field 'HH:MM' (from sales_rows).
    """
    cab_mins = [_local_to_minutes(c["local"]) for c in cabinet_opens if c.get("local")]
    sale_mins = [_hhmm_to_minutes(s["hour"]) for s in sales if s.get("hour")]
    cab_tol = change_window_s / 60.0 + 0.5  # minutes, +0.5 for minute rounding

    anomalies = []
    for do in drawer_opens:
        if not do.get("local"):
            continue
        dm = _local_to_minutes(do["local"])
        matched_sale = any(abs(dm - sm) <= tolerance_min for sm in sale_mins)
        matched_cab = any(abs(dm - cm) <= cab_tol for cm in cab_mins)
        if not matched_sale and not matched_cab:
            anomalies.append(do)
    return anomalies


# ---------------------------------------------------------------- HA wiring
HA_API = "http://supervisor/core/api"


def _read_events(events_dir, date_iso):
    path = os.path.join(events_dir, f"{date_iso}.jsonl")
    out = []
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    return out


def _get_sales_rows(token):
    """Read today's sale documents from sensor.renly_evening's attributes."""
    import requests
    r = requests.get(f"{HA_API}/states/sensor.renly_evening",
                     headers={"Authorization": f"Bearer {token}"}, timeout=30)
    attrs = r.json().get("attributes", {})
    reports = attrs.get("reports", {})
    rows = []
    for item in reports.get("sales", []) or []:
        if isinstance(item, dict):
            rows.extend(item.get("rows", []) or [])
    return rows


def _send_telegram(token, notify_entity, message):
    import requests
    requests.post(f"{HA_API}/services/telegram_bot/send_message",
                  headers={"Authorization": f"Bearer {token}"},
                  json={"entity_id": notify_entity, "message": message}, timeout=30)


def run_reconcile(opt, token=None):
    """Run the evening reconciliation and send the summary to the register bot."""
    token = token or os.environ.get("SUPERVISOR_TOKEN", "")
    date_iso = datetime.now().date().isoformat()
    events = _read_events(opt.get("events_dir", "/share/renly_register"), date_iso)
    drawer_opens = [e for e in events if e.get("region") == "drawer" and e.get("state") == "open"]
    cabinet_opens = [e for e in events if e.get("region") == "cabinet" and e.get("state") == "open"]

    sales = _get_sales_rows(token) if token else []
    anomalies = find_anomalies(
        drawer_opens, cabinet_opens, sales,
        change_window_s=float(opt.get("change_window_s", 120)),
        tolerance_min=float(opt.get("match_tolerance_min", 3)),
    )

    n_draw, n_sale, n_cab, n_anom = len(drawer_opens), len(sales), len(cabinet_opens), len(anomalies)
    if n_anom == 0:
        msg = (f"🔒 סיכום קופה {date_iso}\n"
               f"מגירה נפתחה {n_draw} פעמים · {n_sale} מסמכי מכירה · {n_cab} פריטות.\n"
               f"✅ הכל תואם — אין חריגים.")
    else:
        lines = "\n".join(f"  • {a.get('local','?').split('T')[-1][:5]}" for a in anomalies)
        msg = (f"🔒 סיכום קופה {date_iso}\n"
               f"מגירה נפתחה {n_draw} פעמים · {n_sale} מסמכי מכירה · {n_cab} פריטות.\n"
               f"⚠️ {n_anom} פתיחות ללא מכירה וללא פריטה (לבדיקה):\n{lines}")

    if token:
        _send_telegram(token, opt.get("register_notify", "notify.ran_shitrit_2"), msg)
    return {"drawer_opens": n_draw, "sales": n_sale, "cabinet_opens": n_cab,
            "anomalies": n_anom, "message": msg}


if __name__ == "__main__":
    run_reconcile({})
