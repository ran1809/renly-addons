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
    outliers = [e for e, s in emp.items()
                if s["sales"] >= 5 and s["refund_rate"] >= max(avg * 2, 5)]
    return {"by_employee": emp, "flags": flags,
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
