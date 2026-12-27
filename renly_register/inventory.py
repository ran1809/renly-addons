# -*- coding: utf-8 -*-
"""Inventory-shrinkage detection for the Renly register (Layer 4).

Shrinkage = stock that left WITHOUT a recorded sale.

    expected_closing = opening + received - sold - returned_to_supplier
    shrinkage        = expected_closing - counted_closing      (>0 = missing)

But raw shrinkage is NOISY - by the owner's own point. Goods go out now and the
document lands later:
  - credit / B2B customers who are recorded and PAID only at month-end;
  - consignment, display/demo units, breakage, miscounts.
Within the month the stock looks short although nothing was stolen.

So this layer is a MONTHLY AUDIT AID, never a real-time alert. It:
  - reconciles over a full settlement CYCLE (default a month), so month-end
    credit sales are already recorded by the time we compare;
  - subtracts units known to be out on open credit but not yet documented
    (`open_credit` per item), when the owner / a credit ledger supplies them;
  - applies a tolerance (absolute units + percent + a minimum shekel value) so
    small, normal deviations never surface;
  - lets the owner exclude known credit/consignment item codes;
  - ranks what remains by shekel value, and treats an item with PERSISTENT
    shrinkage across cycles (repeat / growing) as the real theft signal, versus
    a one-off timing gap.

Every flagged item is a LEAD to verify against open credit and supplier invoices
before any conclusion - never an accusation.
"""


def expected_closing(item):
    """Units that SHOULD be on the shelf at the end of the cycle."""
    return (item.get("opening", 0)
            + item.get("received", 0)
            - item.get("sold", 0)
            - item.get("returned_supplier", 0))


def shrinkage_units(item):
    """Missing units after accounting for documented moves AND units known to be
    out on open (not-yet-documented) credit. Positive = missing."""
    gap = expected_closing(item) - item.get("counted", 0)
    return gap - item.get("open_credit", 0)


def _unit_value(item):
    # prefer cost; fall back to price; then 0
    return item.get("unit_cost") or item.get("unit_price") or 0.0


def shrink_value(item):
    s = shrinkage_units(item)
    return round(s * _unit_value(item), 2) if s > 0 else 0.0


def _tolerance(item, tol_units, tol_pct):
    """A gap is normal if it is within max(tol_units, tol_pct * opening)."""
    return max(tol_units, tol_pct * item.get("opening", 0))


def detect_shrinkage(items, tol_units=1, tol_pct=0.03, min_value=30.0,
                     exclude_codes=()):
    """Flag items whose shrinkage exceeds the tolerance AND is worth money.

    items: list of dicts with opening/received/sold/returned_supplier/counted,
           optional open_credit, unit_cost|unit_price, code, name.
    Returns flags sorted by shekel value (largest first). Each flag carries the
    unit gap, its value, and the tolerance it crossed - a lead, not a verdict.
    """
    flags = []
    for it in items:
        if it.get("code") in exclude_codes:
            continue
        s = shrinkage_units(it)
        if s <= 0:
            continue
        tol = _tolerance(it, tol_units, tol_pct)
        val = shrink_value(it)
        if s > tol and val >= min_value:
            flags.append({
                "code": it.get("code", ""),
                "name": it.get("name", ""),
                "missing": round(s, 2),
                "value": val,
                "opening": it.get("opening", 0),
                "sold": it.get("sold", 0),
                "counted": it.get("counted", 0),
                "tolerance": round(tol, 2),
            })
    flags.sort(key=lambda f: f["value"], reverse=True)
    return flags


def persistent_shrinkage(flags_by_cycle, min_cycles=2):
    """Items flagged in several cycles = the real signal (a timing gap closes
    next cycle; theft repeats). flags_by_cycle: {cycle_label: [flags]}.
    Returns [{code, name, cycles:[labels], total_value}] sorted by total value.
    """
    seen = {}
    for label, flags in flags_by_cycle.items():
        for f in flags:
            key = f.get("code") or f.get("name")
            rec = seen.setdefault(key, {"code": f.get("code", ""),
                                        "name": f.get("name", ""),
                                        "cycles": [], "total_value": 0.0})
            rec["cycles"].append(label)
            rec["total_value"] = round(rec["total_value"] + f.get("value", 0), 2)
    out = [r for r in seen.values() if len(r["cycles"]) >= min_cycles]
    out.sort(key=lambda r: r["total_value"], reverse=True)
    return out


def report_text(flags, cycle_label, persistent=None,
                title="ביקורת שחיקת מלאי"):
    """Hebrew audit report. Leads to verify - never an accusation."""
    lines = [f"📦 {title}", f"🗓️ מחזור: {cycle_label}"]
    if not flags:
        lines.append("✅ אין פערי מלאי מעבר לסטייה הרגילה.")
    else:
        total = round(sum(f["value"] for f in flags), 2)
        lines.append(f"⚠️ {len(flags)} פריטים עם פער חריג · שווי כולל ≈ ₪{total:,.0f}")
        lines.append("")
        for f in flags[:10]:
            lines.append(
                f"• {f['name'] or f['code']}: חסרים {f['missing']:g} יח' "
                f"(≈ ₪{f['value']:,.0f}) — נפתח {f['opening']:g}, נמכר {f['sold']:g}, נספר {f['counted']:g}"
            )
    if persistent:
        lines.append("")
        lines.append("🔴 פריטים עם שחיקה חוזרת (מספר מחזורים) — העדיפות לבדיקה:")
        for p in persistent[:5]:
            lines.append(f"• {p['name'] or p['code']}: {len(p['cycles'])} מחזורים, ≈ ₪{p['total_value']:,.0f}")
    lines.append("")
    lines.append("ℹ️ כל פריט הוא לבדיקה מול חשבוניות אשראי/ספק פתוחות לפני מסקנה — לא האשמה.")
    return "\n".join(lines)
