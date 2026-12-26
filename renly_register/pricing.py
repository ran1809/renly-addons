#!/usr/bin/env python3
"""Renly cash-register under-pricing / discount detector (sweethearting).

"Sweethearting" — selling to a friend below the real price, or giving an
unauthorised discount and pocketing the difference — is the most common form of
employee theft. It happens at the LINE level inside a sale, so the document-level
engine (exceptions.py) does not see it.

This module builds a per-item price baseline from the shop's own recent sales and
flags sales priced notably below that baseline. It deliberately ignores items
whose price naturally varies a lot (services like phone charging), so it does not
drown the owner in false alarms.

Input rows are the agent's parsed "sales" report rows:
    {date, hour, code, qty, amount, name, doc}
`amount` is the line total (incl. VAT); unit price = amount / qty.
"""
import statistics


def _f(x, default=0.0):
    try:
        return float(str(x).replace(",", ""))
    except (ValueError, AttributeError, TypeError):
        return default


def unit_price(row):
    q = _f(row.get("qty"), 0.0)
    a = _f(row.get("amount"), 0.0)
    if q <= 0:
        return None
    return a / q


# codes that are not real priced products (generic / category buckets)
_SKIP_CODES = {"", "כללי"}


def build_baseline(sales_rows, min_samples=4, max_cv=0.22, exclude_day=None):
    """Per item code: the typical (median) unit price — but only for items that
    have enough sales AND a stable price (low coefficient of variation). A high-CV
    item (a variable-price service) is dropped so it is never falsely flagged.

    `exclude_day` leaves the day being audited OUT of the baseline, so an unusually
    cheap sale on that day cannot corrupt the item's own baseline (inflate its CV
    and make it disappear)."""
    by_code = {}
    for r in sales_rows:
        if exclude_day is not None and r.get("date") == exclude_day:
            continue
        code = str(r.get("code", "")).strip()
        u = unit_price(r)
        if code in _SKIP_CODES or u is None or u <= 0:
            continue
        slot = by_code.setdefault(code, {"prices": [], "name": r.get("name", "")})
        slot["prices"].append(u)
    base = {}
    for code, d in by_code.items():
        ps = d["prices"]
        if len(ps) < min_samples:
            continue
        mean = statistics.mean(ps)
        med = statistics.median(ps)
        if mean <= 0 or med <= 0:
            continue
        cv = statistics.pstdev(ps) / mean if len(ps) > 1 else 0.0
        if cv > max_cv:          # price too variable (e.g. a service) -> not a baseline
            continue
        base[code] = {"median": round(med, 2), "name": d["name"],
                      "n": len(ps), "cv": round(cv, 2)}
    return base


def detect_underpricing(sales_rows, baseline, day=None, drop_pct=0.20,
                        doc_employee=None):
    """Flag sales priced below the item's stable baseline by more than drop_pct.
    If `day` is given, only that date's sales are checked (the rest built the
    baseline). `doc_employee` maps a document number -> employee (from the copies
    screen) so each flag names who rang it."""
    doc_employee = doc_employee or {}
    flags = []
    for r in sales_rows:
        if day is not None and r.get("date") != day:
            continue
        code = str(r.get("code", "")).strip()
        b = baseline.get(code)
        if not b:
            continue
        u = unit_price(r)
        if u is None or u <= 0:
            continue
        if u < b["median"] * (1 - drop_pct):
            flags.append({
                "code": code, "name": b["name"],
                "sold": round(u, 2), "usual": b["median"],
                "pct": round(100 * (1 - u / b["median"])),
                "when": f"{r.get('date')} {r.get('hour')}",
                "doc": str(r.get("doc", "")),
                "employee": doc_employee.get(str(r.get("doc", "")), ""),
            })
    flags.sort(key=lambda f: -f["pct"])
    return flags


def underpricing_report(flags, title="בדיקת מחירים — מכירות מתחת למחיר הרגיל"):
    if not flags:
        return f"🏷️ {title}\n\n✅ לא נמצאו מכירות חריגות מתחת למחיר."
    lines = [f"🏷️ {title}", "", f"נמצאו {len(flags)} מכירות מתחת למחיר הרגיל (לבדיקה):"]
    for f in flags:
        who = f" — {f['employee']}" if f["employee"] else ""
        lines.append(f"• {f['name'][:35]}: נמכר ₪{f['sold']:,.0f} (רגיל ₪{f['usual']:,.0f}, "
                     f"−{f['pct']}%){who} [{f['when']}, מסמך {f['doc']}]")
    lines += ["", "מחיר נמוך חריג יכול להיות הנחה מוצדקת — או מכירה לחבר/לכיס. כדאי לוודא."]
    return "\n".join(lines)


if __name__ == "__main__":
    import json
    import sys
    rows = json.load(sys.stdin)
    base = build_baseline(rows)
    print(f"baseline items: {len(base)}", file=sys.stderr)
    flags = detect_underpricing(rows, base)
    print(underpricing_report(flags))
