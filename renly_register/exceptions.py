#!/usr/bin/env python3
"""Renly cash-register POS exception engine.

Parses the CashOnTab / Autosoft "העתקי מסמך" (document copies) screen text that
renly_agent scrapes, turns it into structured document rows, and flags the
theft-relevant exceptions per employee:

  * refunds / credit notes (חשבונית מס זיכוי, החזרת כסף)   -> verify on video
  * cash removals          (הוצאת כסף)                      -> verify on video
  * per-employee rates     (refund rate vs the others)      -> outlier flag

Pure functions (no HA / network) so they can be unit-tested. The HA/agent side
feeds `parse_copies(text)` the scraped page text and `detect_exceptions(rows)`
the parsed rows, then builds the daily report + Telegram from the result.

Discounts and under-pricing live INSIDE each invoice (line level) and are a
later layer (needs opening each invoice PDF); this module covers the
document-level exceptions, which is where void/refund/cash-out theft shows up.
"""
import re

# Document types, by the exact Hebrew string CashOnTab prints in "סוג מסמך".
SALE_TYPES   = ["חשבונית מס קבלה", "חשבונית מס", "קבלה", "תעודת משלוח"]
CREDIT_TYPES = ["חשבונית מס זיכוי", "החזרת כסף", "זיכוי"]
CASH_IN      = ["הכנסת כסף"]
CASH_OUT     = ["הוצאת כסף", "משיכת כסף"]
STOCK_TYPES  = ["ספירת מלאי", "הפרשי מלאי"]
VOID_TYPES   = ["ביטול מסמך", "ביטול"]
# order matters: longer / more specific strings first so "חשבונית מס זיכוי"
# is matched before "חשבונית מס".
ALL_TYPES = (CREDIT_TYPES + VOID_TYPES + CASH_IN + CASH_OUT + STOCK_TYPES +
             SALE_TYPES)

_DIR  = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_DATE = re.compile(r"(\d{2}/\d{2}/\d{4})\s+(\d{1,2}:\d{2})")
_DOCNUM = re.compile(r"\b\d{6,}\b")
_AMOUNT = re.compile(r"-?\d[\d,]*\.\d{2}")
_HEB = re.compile(r"[\u0590-\u05FF]+(?:\s+[\u0590-\u05FF]+)*")
_NOISE = {"ראשי", "מציג", "מתוך", "קופה", "מחסן", "תאריך", "עובד", "פעולות",
          "סוג מסמך", "אסמכתא", "שם לקוח", "קוד לקוח"}


def _amount(s):
    try:
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return 0.0


def classify(doc_type):
    if doc_type in CREDIT_TYPES:
        return "credit"
    if doc_type in VOID_TYPES:
        return "void"
    if doc_type in CASH_OUT:
        return "cash_out"
    if doc_type in CASH_IN:
        return "cash_in"
    if doc_type in STOCK_TYPES:
        return "stock"
    if doc_type in SALE_TYPES:
        return "sale"
    return "other"


def parse_copies(text):
    """Turn the scraped 'העתקי מסמך' page text into document rows.

    Each row of the table is anchored on its date+time stamp; the fields after
    it, in order, are: card code, card name (optional), document type, document
    number, reference-2 (optional), total, employee. We read them positionally
    from the type onward, which is robust to the optional/blank fields that
    collapse in the flattened text."""
    t = _DIR.sub("", text)
    # cut the footer ("מציג 1 - 10 מתוך 827 ...") so it is not parsed as a row
    cut = t.find("מציג")
    if cut != -1:
        t = t[:cut]
    rows = []
    marks = list(_DATE.finditer(t))
    for i, m in enumerate(marks):
        seg = t[m.start(): marks[i + 1].start() if i + 1 < len(marks) else len(t)]
        date, hour = m.group(1), m.group(2)
        doc_type = next((d for d in ALL_TYPES if d in seg), "")
        tail = seg[seg.find(doc_type) + len(doc_type):] if doc_type else seg
        dn = _DOCNUM.search(tail)
        doc_num = dn.group(0) if dn else ""
        after_num = tail[dn.end():] if dn else tail
        am = _AMOUNT.search(after_num) or _AMOUNT.search(tail)
        amount = _amount(am.group(0)) if am else 0.0
        # employee = the last Hebrew name in the row (after the amount),
        # excluding the document-type words and header noise.
        after_amt = after_num[am.end():] if am else tail
        names = [h.strip() for h in _HEB.findall(after_amt)
                 if h.strip() and h.strip() not in _NOISE
                 and h.strip() not in ALL_TYPES]
        employee = names[-1] if names else ""
        rows.append({
            "date": date, "hour": hour, "type": doc_type,
            "kind": classify(doc_type), "doc": doc_num,
            "amount": amount, "employee": employee,
        })
    return rows


def has_suspects(result):
    """True if the day has anything worth a human look: a refund/void/cash-out flag,
    a missing (deleted) invoice, or an employee with an outlier refund rate.
    The per-employee summary and the expected-cash figure are context, not suspects."""
    return bool(result.get("flags") or result.get("gaps") or result.get("outliers"))


def parse_pages(texts):
    """Parse several scraped pages of 'העתקי מסמך' and merge them, de-duping by
    document number (the same doc can reappear across page boundaries). Keeps the
    scrape order (newest first)."""
    seen, rows = set(), []
    for t in texts:
        for r in parse_copies(t):
            key = r["doc"] or (r["date"], r["hour"], r["type"], round(r["amount"], 2))
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)
    return rows


def _dkey(d):
    """Sort key for a dd/mm/yyyy date string -> yyyymmdd int."""
    try:
        return int(d[6:10] + d[3:5] + d[0:2])
    except (ValueError, IndexError):
        return 0


def rows_on(rows, date):
    return [r for r in rows if r["date"] == date]


def latest_business_date(rows):
    """Most recent date that actually has documents (skips closed days)."""
    dates = {r["date"] for r in rows if r["date"]}
    return max(dates, key=_dkey) if dates else None


def parse_receipts(text):
    """Parse the 'תקבולים - יומי' (daily receipts) report into totals per payment
    type. Reads the 'סיכום לפי סוג תקבול' summary rows: <count>.00  <amount>.00  <type>."""
    t = _DIR.sub("", text)
    out = {"cash": 0.0, "cash_count": 0, "credit": 0.0, "check": 0.0, "total": 0.0}
    for m in re.finditer(r"(\d[\d,]*\.\d{2})\s+(\d[\d,]*\.\d{2})\s+(מזומן|כרטיס אשראי|שקים|צ'קים|סה\"כ)", t):
        count, amount, typ = _amount(m.group(1)), _amount(m.group(2)), m.group(3)
        if typ == "מזומן":
            out["cash"], out["cash_count"] = amount, int(count)
        elif "אשראי" in typ:
            out["credit"] = amount
        elif typ in ("שקים", "צ'קים"):
            out["check"] = amount
        elif "סה" in typ:
            out["total"] = amount
    return out


def cash_reconciliation(rows, receipts):
    """Expected cash in the drawer at close =
       opening float (הכנסת כסף) + cash sales − cash refunds (החזרת כסף) − cash-out (הוצאת כסף).
    Catches a till that comes up short. It does NOT catch an unrecorded cash sale that
    was pocketed (the books still balance) — that is the magnet/inventory layer's job."""
    float_in = round(sum(r["amount"] for r in rows if r["kind"] == "cash_in"), 2)
    cash_out = round(sum(abs(r["amount"]) for r in rows if r["kind"] == "cash_out"), 2)
    cash_refunds = round(sum(abs(r["amount"]) for r in rows if r["type"] == "החזרת כסף"), 2)
    cash_sales = round(receipts.get("cash", 0.0), 2)
    expected = round(float_in + cash_sales - cash_refunds - cash_out, 2)
    return {"expected": expected, "float": float_in, "cash_sales": cash_sales,
            "cash_count": receipts.get("cash_count", 0),
            "cash_refunds": cash_refunds, "cash_out": cash_out}


def cash_lines(rec):
    """Hebrew lines describing the expected cash in the drawer."""
    parts = [f"פתיחה ₪{rec['float']:,.0f}", f"מזומן ₪{rec['cash_sales']:,.0f}"]
    extra = []
    if rec["cash_refunds"]:
        extra.append(f"החזרים ₪{rec['cash_refunds']:,.0f}")
    if rec["cash_out"]:
        extra.append(f"הוצאות ₪{rec['cash_out']:,.0f}")
    formula = " + ".join(parts) + ("" if not extra else " − " + " − ".join(extra))
    return [f"💵 צפי מזומן בקופה: ₪{rec['expected']:,.0f}", f"   ({formula})",
            "   השווה לספירה בפועל — פער שלילי = חוסר בקופה."]


def report_text(result, date, title="דוח קופה", receipts_text=None, rows=None):
    """Build the Hebrew Telegram daily report from a detect_exceptions() result."""
    emp = result["by_employee"]
    flags = result["flags"]
    lines = [f"📊 {title} — {date}", ""]
    if not emp or all(s["sales"] == 0 and s["refunds"] == 0 for s in emp.values()):
        lines.append("אין תנועות קופה ליום הזה.")
        return "\n".join(lines)
    # per-employee summary
    for e, s in sorted(emp.items(), key=lambda kv: -kv[1]["sales_sum"]):
        if s["sales"] == 0 and s["refunds"] == 0 and s["cash_out"] == 0:
            continue
        part = f"👤 {e}: {s['sales']} מכירות (₪{s['sales_sum']:,.0f})"
        if s["refunds"]:
            word = "זיכוי" if s["refunds"] == 1 else "זיכויים"
            part += f", {s['refunds']} {word} (₪{s['refunds_sum']:,.0f}, {s['refund_rate']}%)"
        if s["cash_out"]:
            word = "הוצאת מזומן" if s["cash_out"] == 1 else "הוצאות מזומן"
            part += f", {s['cash_out']} {word}"
        if s["voids"]:
            word = "ביטול" if s["voids"] == 1 else "ביטולים"
            part += f", {s['voids']} {word}"
        lines.append(part)
    lines.append("")
    # flags to verify on video
    if flags:
        word = "אירוע לבדיקה בוידאו" if len(flags) == 1 else "אירועים לבדיקה בוידאו"
        lines.append(f"🔎 {len(flags)} {word}:")
        for f in flags:
            icon = {"refund": "↩️", "cash_out": "💸", "void": "✖️"}.get(f["kind"], "•")
            lines.append(f"{icon} {f['when']} — ₪{f['amount']:,.0f} — {f['employee']} (מסמך {f['doc']})")
    else:
        lines.append("✅ אין זיכויים/ביטולים/הוצאות מזומן לבדיקה היום.")
    # missing document numbers (deleted invoices)
    gaps = result.get("gaps") or []
    if gaps:
        total_missing = sum(len(g["missing"]) for g in gaps)
        lines += ["", f"🚨 {total_missing} מסמכי מכירה חסרים ברצף (ייתכן שבוטלו/נמחקו):"]
        for g in gaps:
            lines.append(f"• חסר {', '.join(g['missing'])} (בין {g['after']} ל-{g['before']}, {g['when']})")
    # outlier warning
    if result.get("outliers"):
        lines += ["", "⚠️ שיעור זיכויים חריג (גבוה מהממוצע): " + ", ".join(result["outliers"])]
    # expected cash in the drawer (needs the daily receipts report + the day's rows)
    if receipts_text is not None and rows is not None:
        rec = cash_reconciliation(rows, parse_receipts(receipts_text))
        lines += [""] + cash_lines(rec)
    return "\n".join(lines)


def detect_sequence_gaps(rows, max_gap=20):
    """Missing document numbers in the sale-invoice series = a document that was
    created and then DELETED (a classic theft method: ring a sale, pocket the cash,
    delete the invoice). We only look inside a contiguous pulled range, so a gap
    larger than `max_gap` is treated as a page boundary (not pulled), not a deletion."""
    sales = [r for r in rows if r["kind"] == "sale" and r["doc"].isdigit()]
    by_series, gaps = {}, []
    for r in sales:                      # group by number length (each series its own length)
        by_series.setdefault(len(r["doc"]), []).append(r)
    for items in by_series.values():
        items = sorted(items, key=lambda r: int(r["doc"]))
        for a, b in zip(items, items[1:]):
            na, nb = int(a["doc"]), int(b["doc"])
            if 1 < nb - na <= max_gap:
                gaps.append({"missing": [str(m) for m in range(na + 1, nb)],
                             "after": a["doc"], "before": b["doc"],
                             "when": f"{a['date']} {a['hour']}–{b['hour']}",
                             "employee": b["employee"] or a["employee"]})
    return gaps


def detect_exceptions(rows, today=None):
    """Per-employee tallies + a flagged list of document-level exceptions.

    Each refund/credit, cash-out and (if ever recorded) void is flagged for
    video verification: Claude Vision checks the clip at that time for a real
    customer + merchandise; absent => suspicious. Refund RATE per employee is
    compared so an outlier stands out from the others."""
    emp = {}
    flags = []
    # dedupe the credit-note + cash-refund pair (same employee/time/|amount|)
    seen_credit = set()
    for r in rows:
        e = r["employee"] or "?"
        s = emp.setdefault(e, {"sales": 0, "sales_sum": 0.0, "refunds": 0,
                               "refunds_sum": 0.0, "cash_out": 0,
                               "cash_in": 0, "voids": 0})
        k = r["kind"]
        amt = r["amount"]
        if k == "sale":
            s["sales"] += 1
            s["sales_sum"] += amt
        elif k == "credit":
            key = (e, r["date"], r["hour"], round(abs(amt), 2))
            if key not in seen_credit:
                seen_credit.add(key)
                s["refunds"] += 1
                s["refunds_sum"] += abs(amt)
                flags.append({"kind": "refund", "when": f"{r['date']} {r['hour']}",
                              "amount": abs(amt), "employee": e, "doc": r["doc"],
                              "why": "זיכוי/החזר — לוודא בוידאו שהיה לקוח ומוצר"})
        elif k == "cash_out":
            s["cash_out"] += 1
            flags.append({"kind": "cash_out", "when": f"{r['date']} {r['hour']}",
                          "amount": abs(amt), "employee": e, "doc": r["doc"],
                          "why": "הוצאת מזומן — לוודא סיבה/אישור"})
        elif k == "void":
            s["voids"] += 1
            flags.append({"kind": "void", "when": f"{r['date']} {r['hour']}",
                          "amount": abs(amt), "employee": e, "doc": r["doc"],
                          "why": "ביטול מסמך — לוודא בוידאו שהיה לקוח במכירה המקורית"})
        elif k == "cash_in":
            s["cash_in"] += 1
    for e, s in emp.items():
        s["refund_rate"] = round(100 * s["refunds"] / s["sales"], 1) if s["sales"] else 0.0
    # outlier: employees whose refund rate is well above the shop average
    rates = [s["refund_rate"] for s in emp.values() if s["sales"] >= 5]
    avg = sum(rates) / len(rates) if rates else 0.0
    # an outlier needs enough refunds to be meaningful (a single refund never flags)
    outliers = [e for e, s in emp.items()
                if s["sales"] >= 5 and s["refunds"] >= 3
                and s["refund_rate"] >= max(avg * 2, 5)]
    gaps = detect_sequence_gaps(rows)
    return {"by_employee": emp, "flags": flags, "gaps": gaps,
            "avg_refund_rate": round(avg, 1), "outliers": outliers,
            "flag_count": len(flags)}


if __name__ == "__main__":
    import json
    import sys
    data = sys.stdin.read()
    rows = parse_copies(data)
    print(f"parsed {len(rows)} rows", file=sys.stderr)
    for r in rows:
        print(json.dumps(r, ensure_ascii=False), file=sys.stderr)
    print(json.dumps(detect_exceptions(rows), ensure_ascii=False, indent=2))
