# Renly Register Detector

Lightweight watcher for the shop register camera. It reports two things to
Home Assistant and nothing else:

* **drawer** — the cash drawer opened or closed
* **cabinet** — the change-cabinet door opened or closed

Home Assistant does the rest (cross-check against Autosoft, decide
sale / change / anomaly, send the Telegram alert, show the dashboard).

## How it fits together (modular)

```
  Register camera (RTSP)
          │
          ▼
  ┌─────────────────────┐        ┌──────────────────────────────┐
  │  THIS add-on        │  webhook │  Home Assistant (the "brain")│
  │  drawer/cabinet     │ ───────▶ │  cross-check + classify +    │
  │  open/close events  │        │  Telegram alert + dashboard  │
  └─────────────────────┘        └──────────────────────────────┘
```

The add-on is only the **event source**. Later, Frigate can replace it and
post to the **same webhook** — the HA brain never changes.

Because it is a Home Assistant App, it installs in one click and is included
in HA backups, so it moves to a new machine automatically when the backup is
restored.

## Options

| Option | Meaning |
|---|---|
| `rtsp_url` | Camera stream. Default = overhead counter camera (ch3), sub-stream, over Tailscale. |
| `ha_base_url` | Where to POST events (HA, over Tailscale). |
| `ha_webhook_id` | The HA webhook id that receives the events. |
| `poll_seconds` | How often to grab a frame (1.0 = once a second). |
| `debounce_frames` | Consecutive frames needed to confirm a change (filters flicker). |
| `drawer_roi` / `cabinet_roi` | Region to watch, as `x1,y1,x2,y2` in 1920×1080. |
| `drawer_open_below` / `drawer_closed_above` | Brightness thresholds for the drawer (hysteresis). |
| `cabinet_open_above` / `cabinet_closed_below` | Difference thresholds for the cabinet door. |
| `calibrate` | `true` = print live metrics in the log for tuning, **post nothing**. |

## Tuning

1. Set `calibrate: true`, start the add-on, open the **Log** tab.
2. Open and close the drawer / cabinet a few times and watch the `metric`
   values printed for each.
3. Pick thresholds between the closed and open values, set them in Options,
   set `calibrate: false`, restart.
