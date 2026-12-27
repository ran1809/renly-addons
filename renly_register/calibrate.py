# -*- coding: utf-8 -*-
"""Retrospective cash calibration for the Renly register.

The idea (the owner's): we KNOW, from the POS, the times of real transactions.
At each of those moments the register camera recorded what happened. By looking
at the video there we (a) confirm the cash-vision works on real data, (b) learn
what real cash looks like at this counter, and (c) measure the catch rate.

Why a CLIP, not one frame: cash is on the counter for only a few seconds within
a transaction. A single still at the logged minute often misses it (proven: the
POS logged a sale at 18:42 but the frame at 18:42:20 showed no cash). So for each
transaction we pull a short clip around its time and extract many frames; if ANY
frame shows cash, the transaction is a confirmed cash sighting.

This must run where it can BOTH reach the DVR and run ffmpeg - i.e. on the HA
host / an add-on with the DVR route (the same RTSP playback URL the HA generic
camera already streams, so ffmpeg can read it) and /media mapped. Vision is done
by HA's own ai_task (the Claude subscription) through the Core API; frames are
saved under /media so ai_task can attach them via media_source.

Run:  python3 -m renly_register.calibrate transactions.json
where transactions.json is [{"doc","date":"dd/mm/yyyy","time":"HH:MM","amount"}].
"""

import json
import os
import subprocess
import sys
import urllib.request

DVR = os.environ.get("DVR_HOST", "10.0.0.5")
CH = os.environ.get("DVR_REGISTER_CH", "3")
CORE = os.environ.get("CORE_URL", "http://supervisor/core")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
MEDIA_DIR = os.environ.get("CAL_MEDIA_DIR", "/media/cal")
AI_ENTITY = os.environ.get("AI_TASK_ENTITY", "ai_task.claude_ai_task")

# payment window around the logged minute, and how densely to sample it.
# Tunable from the add-on options (no rebuild needed) via cal_before/after/every.
def _opt(key, default):
    try:
        v = json.load(open("/data/options.json", encoding="utf-8")).get(key)
        return int(v) if v not in (None, "", 0) else default
    except Exception:
        return default

WINDOW_BEFORE_S = _opt("cal_before", int(os.environ.get("CAL_BEFORE_S", "35")))
WINDOW_AFTER_S = _opt("cal_after", int(os.environ.get("CAL_AFTER_S", "12")))
EVERY_S = _opt("cal_every", int(os.environ.get("CAL_EVERY_S", "7")))  # a frame every 7s
AI_TIMEOUT = _opt("cal_ai_timeout", 35)

VISION_INSTRUCTIONS = (
    "This is a single frame from the register camera of a mobile-phone shop, "
    "looking down at the counter. Decide ONLY whether real cash (Israeli "
    "banknotes or coins) is being held or exchanged at the counter. Israeli "
    "banknotes: 20 NIS red, 50 NIS green, 100 NIS orange/yellow, 200 NIS blue. "
    "Ignore stickers, phones, packaging, screens, keyboard. Do not guess: if you "
    "do not clearly see cash, set cash_visible=false."
)
VISION_STRUCTURE = {
    "cash_visible": {"description": "true only if real cash is clearly visible",
                     "required": True, "selector": {"boolean": {}}},
    "denominations": {"description": "comma-separated NIS notes seen, empty if none",
                      "required": False, "selector": {"text": {}}},
    "confidence": {"description": "0.0-1.0", "required": True,
                   "selector": {"number": {"min": 0, "max": 1, "step": 0.1}}},
    "note": {"description": "short description", "required": True,
             "selector": {"text": {}}},
}


def _hhmmss(time_str, delta_s=0):
    """'HH:MM' or 'HH:MM:SS' (+/- delta seconds) -> 'HH:MM:SS', clamped to the day."""
    p = [int(x) for x in str(time_str).split(":")]
    while len(p) < 3:
        p.append(0)
    total = max(0, min(86399, p[0] * 3600 + p[1] * 60 + p[2] + delta_s))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def _iso_date(ddmmyyyy):
    d = ddmmyyyy.split("/")
    return f"{d[2]}-{d[1]}-{d[0]}" if len(d) == 3 else ddmmyyyy


def extract_frames(date_ddmmyyyy, time_hhmm, out_prefix):
    """Pull a clip around the transaction via the DVR playback RTSP and extract
    one frame every EVERY_S seconds. Returns (frame paths, debug dict).
    Uses the same playback URL the HA generic camera streams, so ffmpeg reads it."""
    os.makedirs(MEDIA_DIR, exist_ok=True)
    # clear any old frames for this prefix
    for f in os.listdir(MEDIA_DIR):
        if f.startswith(out_prefix + "_") and f.endswith(".jpg"):
            try:
                os.remove(os.path.join(MEDIA_DIR, f))
            except OSError:
                pass
    start = _hhmmss(time_hhmm, -WINDOW_BEFORE_S)
    length = WINDOW_BEFORE_S + WINDOW_AFTER_S
    url = (f"rtsp://{DVR}:554/chID={CH}&date={_iso_date(date_ddmmyyyy)}"
           f"&time={start}&timelen={length}&streamType=main&action=playback")
    pattern = os.path.join(MEDIA_DIR, f"{out_prefix}_%03d.jpg")
    # -t bounds how much of the (real-time) playback stream we read
    cmd = ["ffmpeg", "-y", "-rtsp_transport", "tcp",
           "-i", url, "-t", str(length), "-vf", f"fps=1/{EVERY_S}",
           "-q:v", "3", pattern]
    dbg = {"rc": None, "err": "", "n": 0}
    try:
        p = subprocess.run(cmd, timeout=length + 45,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        dbg["rc"] = p.returncode
        dbg["err"] = (p.stderr or b"").decode("utf-8", "replace")[-300:]
    except subprocess.TimeoutExpired:
        dbg["rc"] = "timeout"
    except Exception as e:
        dbg["rc"] = f"exc:{type(e).__name__}:{str(e)[:80]}"
    frames = sorted(
        os.path.join(MEDIA_DIR, f) for f in os.listdir(MEDIA_DIR)
        if f.startswith(out_prefix + "_") and f.endswith(".jpg"))
    dbg["n"] = len(frames)
    return frames, dbg


def ai_cash_check(frame_path):
    """Ask HA's ai_task whether this frame shows cash. The frame lives under
    /media, so ai_task attaches it via media_source. Returns the verdict dict."""
    rel = os.path.relpath(frame_path, "/media").replace(os.sep, "/")
    payload = {
        "entity_id": AI_ENTITY,
        "task_name": "cash calibration",
        "attachments": [{
            "media_content_id": f"media-source://media_source/local/{rel}",
            "media_content_type": "image/jpeg",
        }],
        "instructions": VISION_INSTRUCTIONS,
        "structure": VISION_STRUCTURE,
    }
    req = urllib.request.Request(
        f"{CORE}/api/services/ai_task/generate_data?return_response=true",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {TOKEN}",
                 "Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=AI_TIMEOUT) as r:
        resp = json.load(r)
    return (resp.get("service_response") or {}).get("data", {})


def calibrate_transaction(txn):
    """Extract frames for one transaction and find the cash moment, if any.
    Returns the transaction enriched with cash_seen, denominations, best frame."""
    prefix = f"{_iso_date(txn['date'])}_{txn.get('doc', '')}".replace("/", "")
    best = {"cash_visible": False, "confidence": 0.0, "denominations": "", "note": ""}
    best_frame = None
    ai_err = ""
    try:
        frames, dbg = extract_frames(txn["date"], txn["time"], prefix)
    except Exception as e:
        frames, dbg = [], {"rc": f"extract_exc:{str(e)[:80]}", "n": 0, "err": ""}
    for fp in frames:
        try:
            v = ai_cash_check(fp)
        except Exception as e:
            ai_err = f"{type(e).__name__}:{str(e)[:80]}"
            v = {"cash_visible": False}
        if v.get("cash_visible") and float(v.get("confidence") or 0) >= float(best.get("confidence") or 0):
            best, best_frame = v, fp
            if float(v.get("confidence") or 0) >= 0.85:
                break  # a confident hit is enough
    return {
        **txn,
        "frames": dbg.get("n", 0),
        "ffmpeg_rc": dbg.get("rc"),
        "ffmpeg_err": dbg.get("err", "")[-180:],
        "ai_err": ai_err,
        "cash_seen": bool(best.get("cash_visible")),
        "denominations": best.get("denominations", ""),
        "confidence": best.get("confidence", 0.0),
        "note": best.get("note", ""),
        "best_frame": best_frame,
    }


def calibrate(transactions, progress=None):
    results = []
    for i, t in enumerate(transactions):
        try:
            r = calibrate_transaction(t)
        except Exception as e:
            r = {**t, "frames": 0, "cash_seen": False, "error": str(e)[:160]}
        results.append(r)
        if progress:
            progress(i + 1, len(transactions), r)
    seen = [r for r in results if r.get("cash_seen")]
    return {
        "results": results,
        "count": len(results),
        "cash_seen": len(seen),
        "catch_rate": round(100 * len(seen) / len(results), 1) if results else 0.0,
    }


def report_text(cal, title="כיול זיהוי מזומן — נתונים אמיתיים"):
    lines = [f"🎓 {title}",
             f"עסקאות שנבדקו: {cal['count']} · זוהה מזומן ב-{cal['cash_seen']} ({cal['catch_rate']}%)",
             ""]
    for r in cal["results"]:
        mark = "💵" if r["cash_seen"] else "▫️"
        den = f" [{r['denominations']}]" if r.get("denominations") else ""
        lines.append(f"{mark} {r['date']} {r['time']} ₪{r.get('amount', '')} — "
                     f"{'מזומן' if r['cash_seen'] else 'לא נראה מזומן'}{den}")
    lines.append("")
    lines.append("ℹ️ 'לא נראה מזומן' = אשראי/העברה, או שהמזומן לא נקלט בפריימים שנדגמו.")
    return "\n".join(lines)


def post_sensor(entity, state, attrs):
    """Publish a result to an HA sensor via the Core API so it can be read back."""
    req = urllib.request.Request(
        f"{CORE}/api/states/{entity}",
        data=json.dumps({"state": str(state)[:255], "attributes": attrs}).encode(),
        headers={"Authorization": f"Bearer {TOKEN}",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        print(f"post_sensor failed: {e}", file=sys.stderr)


def _load_transactions():
    """Transactions from argv (a JSON file) or the add-on options
    (calibrate_transactions: a JSON string)."""
    if len(sys.argv) > 1:
        return json.load(open(sys.argv[1], encoding="utf-8"))
    try:
        opts = json.load(open("/data/options.json", encoding="utf-8"))
        raw = opts.get("calibrate_transactions") or "[]"
        return json.loads(raw)
    except Exception:
        return []


def _progress(done, total, last):
    """After each transaction, publish a live status so it can be watched."""
    post_sensor("sensor.renly_calibration", f"running {done}/{total}", {
        "count": total, "done": done,
        "last_doc": last.get("doc", ""),
        "last_frames": last.get("frames", 0),
        "last_ffmpeg_rc": last.get("ffmpeg_rc"),
        "last_ffmpeg_err": last.get("ffmpeg_err", ""),
        "last_ai_err": last.get("ai_err", ""),
        "last_cash": last.get("cash_seen", False),
        "last_denoms": last.get("denominations", ""),
    })


if __name__ == "__main__":
    try:
        txns = _load_transactions()
        print(f"calibrating {len(txns)} transactions", file=sys.stderr)
        post_sensor("sensor.renly_calibration", f"running 0/{len(txns)}", {"count": len(txns)})
        cal = calibrate(txns, progress=_progress)
        report = report_text(cal)
        print(report)
        try:
            json.dump(cal, open(os.path.join(MEDIA_DIR, "calibration_result.json"), "w"),
                      ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"save failed: {e}", file=sys.stderr)
        post_sensor("sensor.renly_calibration", f"{cal['cash_seen']}/{cal['count']}", {
            "catch_rate": cal["catch_rate"],
            "count": cal["count"],
            "cash_seen": cal["cash_seen"],
            "report": report,
            "results": cal["results"],
        })
    except Exception as e:
        import traceback
        post_sensor("sensor.renly_calibration", "error", {
            "error": f"{type(e).__name__}: {str(e)[:200]}",
            "trace": traceback.format_exc()[-400:],
        })
        raise
