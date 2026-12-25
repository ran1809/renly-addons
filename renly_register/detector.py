#!/usr/bin/env python3
"""
Renly register-drawer / change-cabinet detector — Home Assistant App edition.

Watches the overhead register camera (Provision NVR, channel 3) and reports
OPEN/CLOSED transitions of two regions to Home Assistant over a webhook:

  * drawer  - the cash drawer (dark tray with bills/coins when open)
  * cabinet - the change-cabinet door (light panel protrudes when open)

Modular by design:
  * Detection only. HA owns the Autosoft cross-check, the classification
    (sale / change / anomaly), the Telegram alerts and the dashboard.
  * All tuning (RTSP URL, ROIs, thresholds, webhook) comes from the add-on
    Options screen (/data/options.json) — no code edits to re-tune.
  * Packaged as an HA App, so it installs in one click and travels with HA
    backups to any machine. When Frigate replaces it later, Frigate posts to
    the SAME webhook and the HA brain is unchanged.

Detection method per region:
  drawer  -> mean brightness. CLOSED = bright counter, OPEN = darker tray.
             Threshold with hysteresis.
  cabinet -> mean absolute difference from a stored CLOSED reference. Low
             contrast, so structural diff beats brightness. The reference
             auto-refreshes while confidently closed, to ride lighting drift.

Set calibrate: true in the Options to print live ROI metrics (for tuning the
thresholds against real openings) instead of posting events.
"""

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone

import cv2
import numpy as np
import requests

OPTIONS_PATH = "/data/options.json"   # written by Home Assistant

# ---- defaults; every key is overridden by the add-on Options ----------------
DEFAULTS = {
    "rtsp_url": "rtsp://10.0.0.5:554/chID=3&streamType=sub",
    "ha_base_url": "http://100.123.13.72",
    "ha_webhook_id": "renly_register",
    "poll_seconds": 1.0,
    "debounce_frames": 3,
    "frame_width": 1920,
    "frame_height": 1080,
    "post_snapshot": True,
    "calibrate": False,
    "events_dir": "/share/renly_register",
    "drawer_roi": "760,690,1180,1010",
    "drawer_open_below": 95,
    "drawer_closed_above": 120,
    "cabinet_roi": "560,760,800,910",
    "cabinet_open_above": 22,
    "cabinet_closed_below": 12,
    "cabinet_ref_refresh_seconds": 30,
    # "Lights on" gate. The drawer ROI mean brightness is the signal: a lit,
    # closed drawer reads ~155-168, an open drawer ~115-120, and a dark shop
    # (lights off, before opening / after closing) reads well below 90. If the
    # drawer ROI mean falls below this, the shop is treated as dark/closed and
    # detection is PAUSED — no OPEN events — so a dark frame is never misread as
    # an open drawer. Set it between the open-drawer brightness and lights-off.
    "shop_dark_below": 90,
}


def log(msg):
    print(f"{datetime.now().isoformat(timespec='seconds')} {msg}", flush=True)


def load_options():
    opt = dict(DEFAULTS)
    if os.path.exists(OPTIONS_PATH):
        try:
            with open(OPTIONS_PATH) as fh:
                opt.update(json.load(fh))
        except Exception as exc:  # noqa: BLE001
            log(f"WARN could not read options.json: {exc}")
    return opt


def parse_roi(s):
    x1, y1, x2, y2 = (int(v) for v in str(s).split(","))
    return [x1, y1, x2, y2]


def build_regions(opt):
    return {
        "drawer": {
            "method": "brightness",
            "roi": parse_roi(opt["drawer_roi"]),
            "open_below": opt["drawer_open_below"],
            "closed_above": opt["drawer_closed_above"],
        },
        "cabinet": {
            "method": "refdiff",
            "roi": parse_roi(opt["cabinet_roi"]),
            "open_above": opt["cabinet_open_above"],
            "closed_below": opt["cabinet_closed_below"],
            "ref_refresh_closed_seconds": opt["cabinet_ref_refresh_seconds"],
        },
    }


def crop(frame, roi):
    x1, y1, x2, y2 = roi
    return frame[y1:y2, x1:x2]


def region_metric(gray_roi, region, reference):
    if region["method"] == "brightness":
        return float(gray_roi.mean())
    if reference is None:
        return 0.0
    if reference.shape != gray_roi.shape:
        reference = cv2.resize(reference, (gray_roi.shape[1], gray_roi.shape[0]))
    return float(cv2.absdiff(gray_roi, reference).mean())


def decide(region, metric, is_open):
    """Hysteresis: returns the new boolean open-state."""
    if region["method"] == "brightness":
        if not is_open and metric < region["open_below"]:
            return True
        if is_open and metric > region["closed_above"]:
            return False
    else:  # refdiff
        if not is_open and metric > region["open_above"]:
            return True
        if is_open and metric < region["closed_below"]:
            return False
    return is_open


def append_event_file(opt, name, state, metric):
    """Append each transition to /share/renly_register/<date>.jsonl so the
    evening reconciliation (and debugging) has a durable record, independent
    of the webhook. One JSON object per line."""
    try:
        d = opt.get("events_dir") or "/share/renly_register"
        os.makedirs(d, exist_ok=True)
        now_local = datetime.now()
        path = os.path.join(d, f"{now_local.date().isoformat()}.jsonl")
        rec = {
            "region": name,
            "state": state,
            "ts": datetime.now(timezone.utc).isoformat(),
            "local": now_local.isoformat(timespec="seconds"),
            "metric": round(float(metric), 1),
        }
        with open(path, "a") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        log(f"WARN could not write event file ({name}->{state}): {exc}")


def post_event(opt, name, state, snapshot_jpg):
    """POST the event to the HA webhook as JSON (read in HA via trigger.json).
    JSON parses reliably on the HA webhook; the HA brain grabs its own fresh
    camera snapshot when it needs an image, so no file is attached here."""
    url = f"{opt['ha_base_url']}/api/webhook/{opt['ha_webhook_id']}"
    payload = {
        "region": name,
        "state": state,  # "open" / "closed"
        "ts": datetime.now(timezone.utc).isoformat(),
    }
    try:
        requests.post(url, json=payload, timeout=10)
    except Exception as exc:  # noqa: BLE001
        log(f"WARN webhook post failed ({name}->{state}): {exc}")


def open_capture(opt):
    # TCP transport for RTSP over the VPN (UDP loses frames).
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
    return cv2.VideoCapture(opt["rtsp_url"], cv2.CAP_FFMPEG)


class FrameReader(threading.Thread):
    """Continuously drains the RTSP stream in the background, keeping only the
    newest decoded frame.

    Reading a live RTSP feed only once per second without draining it lets the
    decoder's receive buffer back up until the DVR resets the connection — the
    ~4-5 min periodic "frame grab failed" we saw. A dedicated thread that grabs
    every frame keeps the socket drained and the connection healthy, and always
    hands the detection loop the freshest frame. Reconnects on its own, fast,
    so a real drop costs a second, not minutes."""

    def __init__(self, opt):
        super().__init__(daemon=True)
        self.opt = opt
        self._lock = threading.Lock()
        self._frame = None
        self._ts = 0.0
        self.reopens = 0
        self.stop = threading.Event()

    def _open(self):
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
        cap = cv2.VideoCapture(self.opt["rtsp_url"], cv2.CAP_FFMPEG)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:  # noqa: BLE001
            pass
        return cap

    def run(self):
        cap = self._open()
        backoff = 1.0
        while not self.stop.is_set():
            ok, frame = cap.read()
            if not ok or frame is None:
                cap.release()
                time.sleep(backoff)
                backoff = min(backoff * 2, 10)
                cap = self._open()
                self.reopens += 1
                continue
            backoff = 1.0
            with self._lock:
                self._frame = frame
                self._ts = time.time()
        try:
            cap.release()
        except Exception:  # noqa: BLE001
            pass

    def latest(self):
        with self._lock:
            if self._frame is None:
                return None, self._ts
            return self._frame.copy(), self._ts


def run(opt):
    calibrate = bool(opt.get("calibrate"))
    regions = build_regions(opt)
    fw, fh = int(opt["frame_width"]), int(opt["frame_height"])
    poll = float(opt["poll_seconds"])
    debounce = int(opt["debounce_frames"])

    log(f"starting detector on {opt['rtsp_url']} (calibrate={calibrate})")
    log(f"webhook -> {opt['ha_base_url']}/api/webhook/{opt['ha_webhook_id']}")
    reader = FrameReader(opt)
    reader.start()
    t0 = time.time()
    while reader.latest()[0] is None and time.time() - t0 < 30:
        time.sleep(0.5)
    if reader.latest()[0] is None:
        log("WARN no frame within 30s of start; continuing to retry in background")

    state = {n: {"open": False, "pending": None, "count": 0} for n in regions}
    references = {n: None for n in regions}
    last_closed_since = {n: time.time() for n in regions}

    dark_below = float(opt.get("shop_dark_below", 90))
    drawer_roi = regions["drawer"]["roi"]
    was_dark = False
    last_stream_warn = 0.0

    while True:
        frame, ts = reader.latest()
        # No fresh frame: the background reader is mid-reconnect. Wait rather
        # than treat it as a drawer event; warn occasionally so a long outage
        # is visible in the log.
        if frame is None or (time.time() - ts) > 15:
            if time.time() - last_stream_warn > 30:
                age = int(time.time() - ts) if ts else -1
                log(f"waiting for stream (last frame {age}s ago, reader reopens={reader.reopens})")
                last_stream_warn = time.time()
            time.sleep(poll)
            continue

        if (frame.shape[1], frame.shape[0]) != (fw, fh):
            frame = cv2.resize(frame, (fw, fh))
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)

        # ---- "lights on" gate -------------------------------------------------
        # Use the drawer ROI mean as the shop-lit signal. While the shop is dark
        # (lights off, before opening / after closing), a dark frame reads below
        # every brightness threshold and would be misread as an open drawer, so
        # pause detection entirely and never emit OPEN while dark. On entering
        # the dark state, force any region that was open back to closed so the
        # HA state stays consistent. References are NOT refreshed while dark, so
        # a dark frame is never stored as a cabinet "closed" reference.
        shop_brightness = float(crop(gray, drawer_roi).mean())
        shop_dark = shop_brightness < dark_below
        if calibrate:
            log(f"CAL shop: brightness={shop_brightness:6.1f} dark={shop_dark}")
        if shop_dark:
            if not was_dark:
                log(f"shop dark (brightness={shop_brightness:.1f}) -> detection paused")
                was_dark = True
            for name, region in regions.items():
                state[name]["pending"] = None
                state[name]["count"] = 0
                if state[name]["open"]:
                    state[name]["open"] = False
                    last_closed_since[name] = time.time()
                    log(f"EVENT {name} -> closed (shop went dark)")
                    if not calibrate:
                        append_event_file(opt, name, "closed", shop_brightness)
                        post_event(opt, name, "closed", None)
            time.sleep(poll)
            continue
        if was_dark:
            log(f"shop lit (brightness={shop_brightness:.1f}) -> detection resumed")
            was_dark = False

        for name, region in regions.items():
            groi = crop(gray, region["roi"])
            metric = region_metric(groi, region, references[name])
            now_open = decide(region, metric, state[name]["open"])

            if calibrate:
                log(f"CAL {name}: metric={metric:6.1f} open={now_open}")

            if now_open != state[name]["open"]:
                if state[name]["pending"] == now_open:
                    state[name]["count"] += 1
                else:
                    state[name]["pending"] = now_open
                    state[name]["count"] = 1
                if state[name]["count"] >= debounce:
                    state[name]["open"] = now_open
                    state[name]["pending"] = None
                    state[name]["count"] = 0
                    label = "open" if now_open else "closed"
                    log(f"EVENT {name} -> {label} (metric={metric:.1f})")
                    if not calibrate:
                        append_event_file(opt, name, label, metric)
                        post_event(opt, name, label, None)
                    if not now_open:
                        last_closed_since[name] = time.time()
            else:
                state[name]["pending"] = None
                state[name]["count"] = 0
                if not now_open and region["method"] == "refdiff":
                    stable = time.time() - last_closed_since[name]
                    if stable >= region.get("ref_refresh_closed_seconds", 30):
                        references[name] = groi.copy()
                        last_closed_since[name] = time.time()

            if region["method"] == "refdiff" and references[name] is None \
                    and not state[name]["open"]:
                references[name] = groi.copy()

        time.sleep(poll)


def main():
    opt = load_options()
    try:
        run(opt)
    except KeyboardInterrupt:
        log("stopped by user")
        sys.exit(0)


if __name__ == "__main__":
    main()
