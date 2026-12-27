# -*- coding: utf-8 -*-
"""Per-employee trends over time for the Renly register (Layer: behaviour).

A single day's exception is weak evidence. The strong, data-only theft signal is
a PATTERN that builds up over weeks: an employee whose refund or void rate runs
well above the others, or whose own rate is CLIMBING. Classic loss prevention
("voids for one cashier run well above the rest, late in the shift") lives here.

Feed it a window of daily `detect_exceptions` results (one per day, with a date).
It aggregates per employee, compares each to the team baseline AND to their own
earlier days, and ranks who to watch. It never accuses - it ranks leads.

Needs a store that keeps each day's result (an HA sensor, a file, or a sheet);
this module only does the maths over whatever history it is given.
"""

from .exceptions import _dkey


METRICS = ("sales", "refunds", "voids", "cash_out")


def by_employee_series(daily):
    """daily: [{"date": "dd/mm/yyyy", "result": <detect_exceptions output>}].
    Returns {employee: [per-day dict sorted by date]}.
    """
    series = {}
    for d in sorted(daily, key=lambda x: _dkey(x["date"])):
        for emp, s in d["result"].get("by_employee", {}).items():
            series.setdefault(emp, []).append({
                "date": d["date"],
                "sales": s.get("sales", 0),
                "refunds": s.get("refunds", 0),
                "voids": s.get("voids", 0),
                "cash_out": s.get("cash_out", 0),
                "refund_rate": s.get("refund_rate", 0.0),
            })
    return series


def aggregate(series):
    """{employee: totals over the whole window + refund_rate/void_rate}."""
    agg = {}
    for emp, days in series.items():
        t = {m: sum(x[m] for x in days) for m in METRICS}
        t["days"] = len(days)
        t["refund_rate"] = round(100 * t["refunds"] / t["sales"], 1) if t["sales"] else 0.0
        t["void_rate"] = round(100 * t["voids"] / t["sales"], 1) if t["sales"] else 0.0
        agg[emp] = t
    return agg


def team_baseline(agg, min_sales=10):
    """Shop-wide refund/void rate across employees with enough volume."""
    tot_sales = sum(t["sales"] for t in agg.values() if t["sales"] >= min_sales)
    tot_ref = sum(t["refunds"] for e, t in agg.items() if t["sales"] >= min_sales)
    tot_void = sum(t["voids"] for e, t in agg.items() if t["sales"] >= min_sales)
    return {
        "refund_rate": round(100 * tot_ref / tot_sales, 1) if tot_sales else 0.0,
        "void_rate": round(100 * tot_void / tot_sales, 1) if tot_sales else 0.0,
    }


def trend(days, metric="refund_rate", min_days=4, thresh=2.0):
    """Direction of an employee's metric: compare the first half of the window to
    the second half. Returns (arrow, delta). Needs min_days to mean anything."""
    if len(days) < min_days:
        return ("→", 0.0)
    half = len(days) // 2
    first = days[:half]
    second = days[half:]

    def _mean(xs):
        if metric == "refund_rate":
            s = sum(x["sales"] for x in xs)
            r = sum(x["refunds"] for x in xs)
            return 100 * r / s if s else 0.0
        return sum(x[metric] for x in xs) / len(xs) if xs else 0.0

    delta = round(_mean(second) - _mean(first), 1)
    arrow = "↑" if delta > thresh else ("↓" if delta < -thresh else "→")
    return (arrow, delta)


def rank(daily, min_sales=10, outlier_factor=1.8):
    """The full analysis. Returns a ranked list of employees to watch, each with
    their window metrics, how they compare to the team, their trend, and WHY.
    A watch flag = enough volume AND (rate well above team OR a rising trend)."""
    series = by_employee_series(daily)
    agg = aggregate(series)
    base = team_baseline(agg, min_sales)
    rows = []
    for emp, t in agg.items():
        if t["sales"] < min_sales:
            continue
        r_arrow, r_delta = trend(series[emp], "refund_rate")
        reasons = []
        if base["refund_rate"] and t["refund_rate"] >= base["refund_rate"] * outlier_factor and t["refunds"] >= 3:
            reasons.append(f"שיעור זיכויים {t['refund_rate']}% מול {base['refund_rate']}% בצוות")
        if base["void_rate"] and t["void_rate"] >= base["void_rate"] * outlier_factor and t["voids"] >= 3:
            reasons.append(f"שיעור ביטולים {t['void_rate']}% מול {base['void_rate']}% בצוות")
        if r_arrow == "↑" and t["refunds"] >= 3:
            reasons.append(f"מגמת זיכויים עולה (+{r_delta} נק')")
        rows.append({
            "employee": emp,
            "sales": t["sales"], "refunds": t["refunds"], "voids": t["voids"],
            "cash_out": t["cash_out"], "days": t["days"],
            "refund_rate": t["refund_rate"], "void_rate": t["void_rate"],
            "refund_trend": r_arrow, "refund_delta": r_delta,
            "reasons": reasons, "watch": bool(reasons),
            "score": round(t["refund_rate"] + t["void_rate"] + max(r_delta, 0) * 2, 1),
        })
    rows.sort(key=lambda x: (x["watch"], x["score"]), reverse=True)
    return {"ranked": rows, "baseline": base,
            "watch": [r for r in rows if r["watch"]]}


def report_text(result, window_label, title="מגמות עובדים"):
    """Hebrew trend report - leads to watch, never an accusation."""
    base = result["baseline"]
    lines = [f"📈 {title}", f"🗓️ {window_label}",
             f"צוות: זיכויים {base['refund_rate']}% · ביטולים {base['void_rate']}%", ""]
    watch = result["watch"]
    if not watch:
        lines.append("✅ אין עובד שחורג מהצוות או במגמת עלייה.")
    else:
        lines.append("👀 לבדיקה (לפי עדיפות):")
        for r in watch[:6]:
            lines.append(
                f"• {r['employee']} — {r['sales']} מכירות, זיכויים {r['refund_rate']}% {r['refund_trend']}, "
                f"ביטולים {r['voids']}, הוצאות מזומן {r['cash_out']}"
            )
            for why in r["reasons"]:
                lines.append(f"   ↳ {why}")
    lines.append("")
    lines.append("ℹ️ מגמה היא סימן לבדיקה, לא הוכחה — להצליב עם הווידאו והנסיבות.")
    return "\n".join(lines)
