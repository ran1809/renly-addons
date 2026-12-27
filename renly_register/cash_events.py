# -*- coding: utf-8 -*-
"""Cash-event detection and cross-reference for the Renly register.

Principle (the owner's): cash appears at the counter -> investigate -> if there
is no matching activity in the register within a short window, raise suspicion
and involve the owner.

Two signals, never one. A suspect needs BOTH:
  1. a VISUAL confirmation that real cash was handled (an Israeli banknote seen
     at the counter / hand-to-hand money), produced by a Claude vision pass over
     a register-camera frame, and
  2. the ABSENCE of any register document around that moment.

We never alert on motion or presence alone. A sticker on the counter, a browsing
customer, straightening the desk - none of these are a cash event, and even if a
cheap trigger flags them, the vision step rejects them. This keeps false alarms
at zero, which is the whole point.

This module holds the data model, the cross-reference against the POS documents
parsed by exceptions.py, and the Hebrew report/alert text. The vision itself is
done by the Claude session that grabs the frames (see VISION_PROMPT).
"""

from .exceptions import _dkey  # reuse the dd/mm/yyyy sort key

# --- Israeli banknotes, current series (Series C) -------------------------
# Used to brief the vision pass so it can name a denomination by colour.
NIS_NOTES = {
    "20":  {"color": "אדום",        "figure": "רחל המשוררת"},
    "50":  {"color": "ירוק",        "figure": "שאול טשרניחובסקי"},
    "100": {"color": "כתום/צהוב",   "figure": "לאה גולדברג"},
    "200": {"color": "כחול",        "figure": "נתן אלתרמן"},
}

# The prompt a scheduled Claude session uses when looking at a register frame.
# It must return STRICT JSON and nothing else, so the caller can parse it.
VISION_PROMPT = (
    "אתה בוחן תמונה בודדת ממצלמת הקופה של חנות סלולר. "
    "המטרה: לזהות אך ורק האם מוחלף או מוחזק מזומן אמיתי ליד הקופה. "
    "שטרות ישראליים (סדרה ג'): "
    "20₪ אדום, 50₪ ירוק, 100₪ כתום/צהוב, 200₪ כחול. "
    "התעלם ממדבקות, טלפונים, אריזות, מסכים וכל חפץ שאינו שטר/מטבע. "
    "אל תנחש: אם אינך רואה מזומן בבירור, קבע cash_visible=false. "
    "החזר JSON בלבד, בלי טקסט נוסף, במבנה: "
    '{"cash_visible": bool, "denominations": ["20"|"50"|"100"|"200"...], '
    '"hand_to_hand": bool, "confidence": 0.0-1.0, "note": "תיאור קצר"}'
)

# Document kinds (from exceptions.classify) that legitimately explain cash being
# handled at the register. If ANY of these appears near a cash event, the event
# is considered accounted for. None in the window -> suspect.
#   sale     - a sale was rung (cash came in)
#   credit   - a refund (cash went out)
#   cash_in  - float / cash added to the drawer
#   cash_out - cash removed, pickup
#   void     - a cancelled sale (often paired with a cash move)
ACCOUNTING_KINDS = {"sale", "credit", "cash_in", "cash_out", "void"}


def hhmmss_to_sec(s):
    """'HH:MM:SS' or 'HH:MM' -> seconds since midnight (int). Bad input -> -1."""
    try:
        parts = [int(p) for p in str(s).strip().split(":")]
        while len(parts) < 3:
            parts.append(0)
        h, m, sec = parts[:3]
        return h * 3600 + m * 60 + sec
    except (ValueError, AttributeError):
        return -1


def make_event(date, time, denominations=None, hand_to_hand=False,
               confidence=0.0, note="", source="register"):
    """Build one cash-event record from a vision verdict.

    date: 'dd/mm/yyyy', time: 'HH:MM:SS' (the frame's timestamp).
    """
    return {
        "date": date,
        "time": time,
        "sec": hhmmss_to_sec(time),
        "denominations": list(denominations or []),
        "amount_est": sum(int(d) for d in (denominations or []) if str(d).isdigit()),
        "hand_to_hand": bool(hand_to_hand),
        "confidence": float(confidence),
        "note": note,
        "source": source,
    }


def _docs_near(event, rows, window_sec, kinds):
    """All documents on the same date whose time is within +/-window_sec of the
    event, limited to the given kinds (None = any kind)."""
    near = []
    for r in rows:
        if r.get("date") != event["date"]:
            continue
        if kinds is not None and r.get("kind") not in kinds:
            continue
        rs = hhmmss_to_sec(r.get("hour", ""))
        if rs < 0 or event["sec"] < 0:
            continue
        if abs(rs - event["sec"]) <= window_sec:
            near.append((abs(rs - event["sec"]), r))
    near.sort(key=lambda x: x[0])
    return [r for _, r in near]


def cross_reference(events, rows, window_min=4, min_confidence=0.6,
                    kinds=ACCOUNTING_KINDS):
    """Match each confirmed cash event against the register documents.

    A suspect = a cash event (cash_visible, confidence >= min_confidence) with NO
    accounting document within +/-window_min minutes. Everything else is matched
    (accounted for) and kept only as context.

    Returns {suspects, matched, ignored, window_min, counts}.
    ignored = low-confidence events (kept so the learning period can see them).
    """
    window_sec = int(window_min * 60)
    suspects, matched, ignored = [], [], []
    for ev in events:
        if ev["confidence"] < min_confidence:
            ignored.append(ev)
            continue
        near = _docs_near(ev, rows, window_sec, kinds)
        if near:
            matched.append({"event": ev, "docs": near})
        else:
            # widen once with no kind filter, to report WHAT was (not) nearby
            any_near = _docs_near(ev, rows, window_sec, None)
            suspects.append({"event": ev, "docs_any": any_near})
    suspects.sort(key=lambda s: _dkey(s["event"]["date"]) * 100000 + s["event"]["sec"])
    return {
        "suspects": suspects,
        "matched": matched,
        "ignored": ignored,
        "window_min": window_min,
        "counts": {
            "events": len(events),
            "confirmed": len(suspects) + len(matched),
            "matched": len(matched),
            "suspect": len(suspects),
            "low_conf": len(ignored),
        },
    }


def _denoms_str(ev):
    ds = ev.get("denominations") or []
    return "+".join("₪" + str(d) for d in ds) if ds else "מזומן"


def alert_text(suspect, date, window_min):
    """One Telegram alert for a single suspect - 'involve me'."""
    ev = suspect["event"]
    lines = [
        "🚨 חשד: מזומן ללא תיעוד בקופה",
        f"🕒 {date} · {ev['time']}",
        f"💵 נראה: {_denoms_str(ev)}"
        + (" (מיד ליד)" if ev.get("hand_to_hand") else ""),
    ]
    if ev.get("note"):
        lines.append(f"👁️ {ev['note']}")
    lines.append(f"❌ אין מסמך בקופה בטווח ±{window_min} דק'.")
    return "\n".join(lines)


def learning_summary(result, date, title="סיכום לימוד — גלאי מזומן"):
    """The quiet-period report: counts only, no per-event alert. Lets the owner
    and us see what the detector catches before it is allowed to alert."""
    c = result["counts"]
    lines = [
        f"🔇 {title}",
        f"📅 {date}",
        f"👁️ אירועי מזומן שנבדקו: {c['events']}",
        f"✅ תואמו למסמך בקופה: {c['matched']}",
        f"🚨 חשודים (מזומן בלי מסמך): {c['suspect']}",
    ]
    if c["low_conf"]:
        lines.append(f"❔ ודאות נמוכה (לא נספרו): {c['low_conf']}")
    lines.append(f"\n(חלון הצלבה: ±{result['window_min']} דק'. מצב לימוד — לא נשלחות התראות פר-אירוע.)")
    if result["suspects"]:
        lines.append("\nדוגמאות חשד לבדיקה:")
        for s in result["suspects"][:5]:
            ev = s["event"]
            lines.append(f"• {ev['time']} — {_denoms_str(ev)} — {ev.get('note','')[:40]}")
    return "\n".join(lines)
