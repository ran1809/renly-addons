"""Renly Agent - Home Assistant add-on.

Reads reports from CashOnTab (read-only) and publishes them to Home Assistant
sensors, where the Renly Claude agent picks them up through the HA connector.

The CashOnTab password lives only in this add-on's options (/data/options.json).
It is never published, logged or sent anywhere except the CashOnTab login form.

Jobs arrive two ways:
  * on a schedule (morning / midday / evening, Sun-Fri)
  * on demand through stdin, e.g. the HA service
      hassio.addon_stdin  {"addon": "<slug>", "input": {"job": "explore"}}
"""
import base64
import datetime as dt
import io
import json
import os
import queue
import re
import sys
import threading
import time
import traceback
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright

OPTIONS_FILE = "/data/options.json"
STATE_FILE = "/data/browser_state.json"
HA_API = "http://supervisor/core/api"
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
MAX_TEXT = 60000

# Clicks on anything whose label contains one of these are refused (read-only).
BLOCKED_WORDS = ["מחק", "שמור", "אישור", "אשר", "עדכן", "ביטול מסמך", "הפק מסמך",
                 "שלח", "צור", "יצירת", "הוסף", "ערוך", "delete", "save", "submit"]

jobs = queue.Queue()
TZ = ZoneInfo("Asia/Jerusalem")


def now():
    return dt.datetime.now(TZ)


def log(msg):
    print(f"[{now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def options():
    with open(OPTIONS_FILE, encoding="utf-8") as f:
        return json.load(f)


MIN_FREE_TO_START_MB = 1200   # do not start a job below this
MIN_FREE_RUNNING_MB = 600     # kill the browser below this
JOB_TIMEOUT_S = 300           # hard limit per job
MAX_PDF_MB = 8


def mem_available_mb():
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 99999


class Guard(threading.Thread):
    """Kills the browser if memory gets low or the job runs too long."""
    def __init__(self, killer):
        super().__init__(daemon=True)
        self.killer, self.stop, self.reason = killer, threading.Event(), None
        self.start_t = time.time()

    def run(self):
        while not self.stop.wait(2):
            free = mem_available_mb()
            if free < MIN_FREE_RUNNING_MB:
                self.reason = f"low memory ({free} MB free)"
            elif time.time() - self.start_t > JOB_TIMEOUT_S:
                self.reason = "job timeout"
            if self.reason:
                log(f"guard: {self.reason} - restarting add-on")
                try:
                    status(f"stopped: {self.reason}")
                except Exception:
                    pass
                os._exit(1)  # the HA watchdog starts us again, clean


# ---------------------------------------------------------------- publishing
def publish(name, state, attrs):
    """Write a sensor into Home Assistant: sensor.renly_<name>."""
    if not TOKEN:
        log("no SUPERVISOR_TOKEN, cannot publish")
        return
    attrs = dict(attrs)
    attrs["friendly_name"] = f"Renly {name}"
    attrs["updated"] = now().isoformat(timespec="seconds")
    r = requests.post(f"{HA_API}/states/sensor.renly_{name}",
                      headers={"Authorization": f"Bearer {TOKEN}"},
                      json={"state": str(state)[:250], "attributes": attrs},
                      timeout=30)
    log(f"published sensor.renly_{name}: {r.status_code}")


def status(text, job=None):
    publish("agent_status", text, {"job": job or ""})


# ---------------------------------------------------------------- browser
class CashOnTab:
    def __init__(self, pw, opts):
        self.opts = opts
        self.base = opts["cashontab_url"].rstrip("/")
        self.browser = pw.chromium.launch(headless=True, args=[
            "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
            "--disable-extensions", "--renderer-process-limit=1",
            "--js-flags=--max-old-space-size=384"])
        kwargs = {"locale": "he-IL", "timezone_id": "Asia/Jerusalem",
                  "viewport": {"width": 1400, "height": 900},
                  "accept_downloads": True}
        if os.path.exists(STATE_FILE):
            kwargs["storage_state"] = STATE_FILE
        self.ctx = self.browser.new_context(**kwargs)
        self.page = self.ctx.new_page()
        self.page.set_default_timeout(30000)

    def close(self):
        try:
            self.ctx.storage_state(path=STATE_FILE)
        except Exception:
            pass
        self.browser.close()

    # -- login -------------------------------------------------------------
    def logged_in(self):
        return self.page.locator("ul.ant-menu-root").count() > 0

    def login(self):
        p = self.page
        p.goto(self.base, wait_until="networkidle")
        time.sleep(2)
        if self.logged_in():
            log("session still valid")
            return
        log("logging in")
        p.get_by_placeholder("קוד חברה").fill(self.opts["cashontab_company"])
        p.get_by_placeholder("שם משתמש").fill(self.opts["cashontab_user"])
        p.get_by_placeholder("סיסמה").fill(self.opts["cashontab_password"])
        p.get_by_role("button", name="התחבר").click()
        p.wait_for_selector("ul.ant-menu-root", timeout=45000)
        time.sleep(2)
        self.ctx.storage_state(path=STATE_FILE)
        log("logged in")

    def home(self):
        self.page.goto(self.base, wait_until="networkidle")
        time.sleep(2)
        if not self.logged_in():
            self.login()

    # -- navigation --------------------------------------------------------
    @staticmethod
    def check_safe(label):
        low = label.lower()
        for w in BLOCKED_WORDS:
            if w in low:
                raise RuntimeError(f"blocked click (read-only): {label}")

    def menu(self, text):
        self.check_safe(text)
        self.page.locator("ul.ant-menu-root li", has_text=text).first.click()
        time.sleep(2)

    def tab(self, text):
        self.check_safe(text)
        self.page.locator(".ant-menu-horizontal .ant-menu-item", has_text=text).first.click()
        time.sleep(2)

    def click(self, text, exact=False):
        self.check_safe(text)
        self.page.get_by_text(text, exact=exact).first.click()
        time.sleep(1.5)

    def click_css(self, css):
        el = self.page.locator(css).first
        self.check_safe(el.inner_text(timeout=5000) or "")
        el.click()
        time.sleep(1.5)

    def fill(self, label, value):
        p = self.page
        loc = p.get_by_placeholder(label)
        if loc.count() == 0:
            loc = p.get_by_label(label)
        loc.first.fill(value)
        time.sleep(0.5)

    def set_date(self, label, value):
        """antd date picker: open the field under a label, type the date, Enter."""
        p = self.page
        item = p.locator(".ant-form-item", has_text=label).first
        inp = item.locator("input").first
        inp.click()
        inp.press("Control+a")
        inp.type(value)
        inp.press("Enter")
        time.sleep(0.8)

    def pick_date(self, placeholder, day):
        """antd v3 DatePicker: open it and click the day cell (title 'December 23, 2026')."""
        p = self.page
        p.locator(f"input.ant-calendar-picker-input[placeholder='{placeholder}']").first.click()
        time.sleep(1)
        box = p.locator(".ant-calendar-picker-container:visible").last
        title = f"{day:%B} {day.day}, {day.year}"
        for _ in range(24):
            cell = box.locator(f"td[title='{title}'] .ant-calendar-date")
            if cell.count():
                cell.first.click()
                time.sleep(0.8)
                return
            first = box.locator("td.ant-calendar-cell").first.get_attribute("title") or ""
            shown = dt.datetime.strptime(first, "%B %d, %Y").date() if first else day
            btn = ".ant-calendar-prev-month-btn" if day < shown else ".ant-calendar-next-month-btn"
            box.locator(btn).first.click()
            time.sleep(0.5)
        raise RuntimeError(f"could not pick date {day}")

    def pick_range(self, start, end):
        """antd v3 RangePicker (inputs with placeholder Start/End): click start day, then end day."""
        p = self.page
        p.locator("input[placeholder='Start']").first.click()
        time.sleep(1)
        box = p.locator(".ant-calendar-picker-container:visible").last
        for day in (start, end):
            title = f"{day:%B} {day.day}, {day.year}"
            for _ in range(24):
                cell = box.locator(f"td[title='{title}'] .ant-calendar-date")
                if cell.count():
                    cell.first.click()
                    time.sleep(0.8)
                    break
                box.locator(".ant-calendar-prev-month-btn").first.click()
                time.sleep(0.5)
            else:
                raise RuntimeError(f"could not pick date {day}")
        time.sleep(0.5)

    def set_range(self, start, end):
        if not self.page.locator("input.ant-calendar-picker-input[placeholder='התחלה']").count():
            self.pick_range(start, end)
            log(f"range picker set {start} - {end}")
            return
        self.pick_date("התחלה", start)
        self.pick_date("סיום", end)
        vals = self.page.evaluate("() => [...document.querySelectorAll('input.ant-calendar-picker-input')].map(e => e.value)")
        log(f"date range now {vals}")

    def select(self, label, option):
        """antd select: open the select near a label, pick an option by text."""
        p = self.page
        item = p.locator(".ant-form-item", has_text=label).first
        item.locator(".ant-select").first.click()
        time.sleep(0.8)
        p.locator(".ant-select-dropdown:visible li", has_text=option).first.click()
        time.sleep(0.8)

    # -- extraction --------------------------------------------------------
    def page_text(self):
        return self.page.locator("body").inner_text()[:MAX_TEXT]

    def controls(self):
        """Visible buttons, menu items, tabs and inputs - for calibration."""
        js = """() => {
          const vis = e => e.offsetParent !== null;
          const t = e => (e.innerText || e.value || e.placeholder || e.getAttribute('aria-label') || '').trim().slice(0,60);
          const pick = sel => [...document.querySelectorAll(sel)].filter(vis).map(t).filter(Boolean);
          return {
            menu: pick('ul.ant-menu-root > li'),
            tabs: pick('.ant-menu-horizontal .ant-menu-item, .ant-tabs-tab'),
            buttons: pick('button, .ant-btn'),
            inputs: [...document.querySelectorAll('input')].filter(vis).map(e => (e.placeholder || e.name || e.type)),
            labels: pick('.ant-form-item-label label'),
            iframes: [...document.querySelectorAll('iframe')].map(f => (f.src||'').slice(0,40)),
          };
        }"""
        return self.page.evaluate(js)

    def pdf_text(self, wait=40):
        """Fetch the blob PDF shown in the report iframe and return its text."""
        p = self.page
        deadline = time.time() + wait
        src = None
        while time.time() < deadline:
            src = p.evaluate("() => { const f=[...document.querySelectorAll('iframe')].find(f=>f.src && f.src.startsWith('blob:')); return f ? f.src : null; }")
            if src:
                break
            time.sleep(1)
        if not src:
            raise RuntimeError("report PDF did not appear")
        size = p.evaluate("""async (src) => { const r = await fetch(src);
            window.__renlyPdf = new Uint8Array(await r.arrayBuffer()); return window.__renlyPdf.length; }""", src)
        if size > MAX_PDF_MB * 1024 * 1024:
            raise RuntimeError(f"report PDF too large ({size // 1024} KB), narrow the dates")
        chunks, step = [], 512 * 1024
        for off in range(0, size, step):
            chunks.append(base64.b64decode(p.evaluate("""([o, n]) => {
                const u = window.__renlyPdf.subarray(o, o + n); let s = '';
                for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000));
                return btoa(s); }""", [off, step])))
        p.evaluate("() => { window.__renlyPdf = null; }")
        data = b"".join(chunks)
        log(f"report PDF {len(data) // 1024} KB")
        with open("/tmp/report.pdf", "wb") as f:
            f.write(data)
        import resource
        import subprocess

        def limit():
            resource.setrlimit(resource.RLIMIT_AS, (500 * 1024 * 1024,) * 2)
        out = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", "/tmp/report.pdf", "-"],
                             capture_output=True, timeout=90, preexec_fn=limit)
        text = out.stdout.decode("utf-8", "replace")
        log(f"report text {len(text)} chars")
        return text


def fix_rtl(text):
    """pdfplumber returns Hebrew runs in visual order; reverse Hebrew runs per line."""
    heb = re.compile(r"[\u0590-\u05FF][\u0590-\u05FF\s\"'\-]*[\u0590-\u05FF]|[\u0590-\u05FF]")
    out = []
    for line in text.splitlines():
        out.append(heb.sub(lambda m: m.group(0)[::-1], line))
    return "\n".join(out)


DIR_MARKS = re.compile("[\u200e\u200f\u202a-\u202e]")
NUM_START = re.compile(r"^\s*(-?[\d,]+\.\d\d)\s")


def parse_rows(text):
    """Turn a pdftotext -layout report into rows. A row is a blank-line separated block
    with one line that starts with a number; long names wrap onto the lines around it."""
    rows = []
    for block in re.split(r"\n\s*\n", DIR_MARKS.sub("", text)):
        lines = [l for l in block.splitlines() if l.strip()]
        main = [l for l in lines if NUM_START.match(l)]
        if len(main) != 1:
            continue
        m = main[0]
        parts = m.split()
        extra = " ".join(l.strip() for l in lines if l is not m)
        rows.append({"num": parts[0], "line": " ".join(parts), "extra": extra})
    return rows


TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):[0-5]\d\b")


def attendance_rows(text):
    """Best effort: each line with a time, kept with its text (parsed fully by the report task)."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line and TIME_RE.search(line):
            out.append(line[:300])
    return out[:300]


def stock_rows(text):
    out = []
    for r in parse_rows(text):
        toks = r["line"].split()
        if len(toks) < 4 or "סה" in r["line"]:
            continue
        qty = toks[0]
        code, barcode = toks[-1], toks[-2]
        middle = " ".join(toks[1:-2])
        out.append({"qty": float(qty.replace(",", "")), "barcode": barcode, "code": code,
                    "text": (middle + " " + r["extra"]).strip()})
    return out


# ---------------------------------------------------------------- steps
def run_steps(c, steps):
    """Run a list of steps. Each step is a dict with one action key."""
    results = []
    for st in steps:
        log(f"step {json.dumps(st, ensure_ascii=False)}")
        if "menu" in st:
            c.menu(st["menu"])
        elif "tab" in st:
            c.tab(st["tab"])
        elif "click" in st:
            c.click(st["click"], st.get("exact", False))
        elif "css" in st:
            c.click_css(st["css"])
        elif "fill" in st:
            c.fill(st["fill"], st["value"])
        elif "html" in st:
            results.append({"html_of": st["html"], "html": c.page.evaluate(
                "(sel) => [...document.querySelectorAll(sel)].slice(0, 5).map(e => e.outerHTML.slice(0, 6000))", st["html"])})
        elif "type" in st:
            el = c.page.locator(st["type"]).nth(st.get("nth", 0))
            el.click()
            if st.get("clear", True):
                el.press("Control+a")
                el.press("Backspace")
            el.type(st.get("text", ""), delay=40)
            if st.get("enter"):
                el.press("Enter")
            time.sleep(0.8)
        elif "clickcss" in st:
            c.click_css(st["clickcss"])
        elif "value" in st and "fill" not in st:
            results.append({"values_of": st["value"], "values": c.page.evaluate(
                "(sel) => [...document.querySelectorAll(sel)].map(e => e.value)", st["value"])})
        elif "range" in st:
            d = [dt.date.fromisoformat(x) for x in (st.get("range") or [])]
            today = now().date()
            if st.get("days_back"):
                today = today - dt.timedelta(days=int(st["days_back"]))
            c.set_range(d[0] if d else today, d[1] if len(d) > 1 else (d[0] if d else today))
        elif "date" in st:
            c.set_date(st["date"], st.get("value") or now().strftime("%d/%m/%Y"))
        elif "select" in st:
            c.select(st["select"], st["option"])
        elif "wait" in st:
            time.sleep(float(st["wait"]))
        elif "home" in st:
            c.home()
        elif "pdf" in st:
            txt = c.pdf_text()
            item = {"pdf": st.get("pdf")}
            limit_text = MAX_TEXT
            if st.get("pdf") == "stock":
                item["rows"] = stock_rows(txt)
            elif st.get("pdf") == "attendance":
                item["rows"] = attendance_rows(txt)
                limit_text = 20000
            elif st.get("pdf") == "sales":
                rows = sales_rows(txt)
                if st.get("codes"):
                    rows = [r for r in rows if r.get("code") in st["codes"]]
                item["rows"] = rows
                limit_text = 20000  # rows hold the full data
            item["text"] = txt[:limit_text]
            if len(txt) > limit_text:
                item["truncated"] = True
                item["tail"] = txt[-5000:]
            item["chars"] = len(txt)
            results.append(item)
        elif "text" in st:
            results.append({"text_of": st.get("text"), "text": c.page_text()})
        elif "controls" in st:
            results.append({"controls": c.controls()})
        else:
            raise RuntimeError(f"unknown step {st}")
    return results


# Report recipes. Calibrated remotely; adjust with the "steps" job first.
RECIPES = {
    "dashboard": [{"home": 1}, {"menu": "חדר מצב"}, {"wait": 3}, {"text": "dashboard"}],
    "stock": [{"home": 1}, {"menu": "מלאי"}, {"tab": "יתרת מלאי פריטים"},
              {"click": "הצג דו\"ח"}, {"pdf": "stock"}],
    "attendance": [{"home": 1}, {"menu": "עובדים"}, {"tab": "דו\"ח נוכחות"}, {"wait": 2},
                   {"range": []}, {"click": "מפורט 1", "exact": True},
                   {"click": "הצג דו\"ח"}, {"pdf": "attendance"}],
    "sales": [{"home": 1}, {"menu": "דוחות מכירות"}, {"tab": "מפורט"},
              {"select": "דוח מכירות מפורט לפי", "option": "מסמך"}, {"range": []},
              {"click": "הצג דו\"ח"}, {"pdf": "sales"}],
}
SCHEDULED = {"morning": ["dashboard", "stock", "sales"],
             "midday": ["dashboard", "sales", "stock"],
             "evening": ["dashboard", "sales", "stock"]}


def do_job(job):
    name = job.get("job", "explore")
    log(f"job {name}")
    status("running", name)
    if name == "set_telegram":
        json.dump({"token": job["token"], "chat_id": job["chat_id"]}, open(TG_FILE, "w"))
        os.chmod(TG_FILE, 0o600)
        status("telegram configured", name)
        return
    if name == "tg_test":
        tg_send(job.get("text", "בדיקה"))
        status("idle", name)
        return
    opts = options()
    if not opts.get("cashontab_user") or not opts.get("cashontab_password"):
        status("missing credentials in add-on options", name)
        return
    free = mem_available_mb()
    if free < MIN_FREE_TO_START_MB:
        status(f"skipped: low memory ({free} MB free)", name)
        return
    with sync_playwright() as pw:
        c = CashOnTab(pw, opts)
        guard = Guard(c.browser.close)
        guard.start()
        try:
            c.login()
            if name == "explore":
                res = run_steps(c, job.get("steps", []) + [{"controls": 1}, {"text": "page"}])
                publish("explore", "ok", {"results": res})
            elif name == "steps":
                res = run_steps(c, job["steps"])
                publish(job.get("sensor", "steps"), "ok", {"results": res})
            elif name == "watch_general":
                watch_general(c)
            elif name == "serials":
                serials_check(c, job)
            elif name in RECIPES:
                res = run_steps(c, RECIPES[name])
                publish(name, "ok", {"results": res})
            elif name in SCHEDULED:
                out = {}
                for r in SCHEDULED[name]:
                    try:
                        steps = [dict(st) for st in RECIPES[r]]
                        if job.get("days_back"):
                            for st in steps:
                                if "range" in st:
                                    st["days_back"] = job["days_back"]
                        out[r] = run_steps(c, steps)
                    except Exception as e:  # keep going with the other reports
                        out[r] = {"error": str(e)}
                day = now().date() - dt.timedelta(days=int(job.get("days_back") or 0))
                publish(job.get("sensor", name), day.isoformat(), {"reports": out, "report_date": day.isoformat()})
            else:
                raise RuntimeError(f"unknown job {name}")
            status("idle", name)
        except Exception as e:
            log(traceback.format_exc())
            status(f"error: {e}"[:250], name)
            try:
                publish("last_error", "error", {"job": name, "error": str(e)[:2000],
                                                "controls": c.controls()})
            except Exception:
                pass
        finally:
            guard.stop.set()
            if guard.reason:
                status(f"stopped: {guard.reason}", name)
            try:
                c.close()
            except Exception:
                pass


# ---------------------------------------------------------------- loops
def stdin_loop():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            job = json.loads(line)
            if isinstance(job, str):
                job = {"job": job}
        except json.JSONDecodeError:
            job = {"job": line}
        jobs.put(job)


def schedule_loop():
    done = set()
    while True:
        try:
            opts = options()
            n = now()
            if n.weekday() != 5:  # Saturday (Mon=0 .. Sun=6) has no reports
                for key in ("morning", "midday", "evening"):
                    hhmm = opts.get(f"{key}_time", "")
                    tag = f"{n.date()}-{key}"
                    if hhmm and n.strftime("%H:%M") == hhmm and tag not in done:
                        done.add(tag)
                        jobs.put({"job": key})
        except Exception:
            log(traceback.format_exc())
        time.sleep(20)


# ---------------------------------------------------------------- telegram + "כללי" watch
TG_FILE = "/data/telegram.json"
SEEN_FILE = "/data/general_seen.json"
SALE_RE = re.compile(r"^(-?[\d,]+\.\d\d)\s+\S+\s+\S+\s+(-?[\d.,]+)\s+(.*?)\s*(\S+)\s+(\d\d/\d\d/\d{4})\s+(\d\d:?\d*)\S*\s+(\d+)$")


def tg_conf():
    try:
        return json.load(open(TG_FILE))
    except Exception:
        return {}


def tg_send(text):
    c = tg_conf()
    if not c.get("token") or not c.get("chat_id"):
        log("telegram not configured")
        return False
    r = requests.post(f"https://api.telegram.org/bot{c['token']}/sendMessage",
                      data={"chat_id": c["chat_id"], "text": text,
                            "disable_web_page_preview": "true"}, timeout=20)
    log(f"telegram send: {r.status_code}")
    return r.ok


def sales_rows(text):
    out = []
    for r in parse_rows(text):
        m = SALE_RE.match(r["line"])
        if not m:
            continue
        amount, qty, middle, code, date, hour, doc = m.groups()
        out.append({"amount": amount, "qty": qty, "name": (middle + " " + r["extra"]).strip(),
                    "code": code, "date": date, "hour": hour.rstrip(":"), "doc": doc})
    return out


GENERAL_STEPS = [{"home": 1}, {"menu": "דוחות מכירות"}, {"tab": "מפורט"},
                 {"select": "דוח מכירות מפורט לפי", "option": "מסמך"}, {"range": []},
                 {"click": "הצג דו\"ח"}, {"pdf": "sales"}]


DEVICE_NAME_RE = re.compile(r"iphone|איפון|galaxy|samsung|note|redmi|xiaomi|pixel", re.I)
IMEI_RE = re.compile(r"(?<!\d)\d{15}(?!\d)")


def device_sales(rows):
    out = []
    for r in rows:
        name = r.get("name", "")
        try:
            amt = float(str(r.get("amount", "0")).replace(",", ""))
        except ValueError:
            amt = 0
        if amt <= 0:
            continue
        if name.startswith("מכשירים") or (r.get("code") == "כללי" and DEVICE_NAME_RE.search(name) and amt >= 500):
            out.append(r)
    return out


def invoice_notes_text(text):
    """Lines between the items header and the totals line: item lines and their notes."""
    t = re.sub("[\u200e\u200f\u202a-\u202e]", "", text)
    lines = t.splitlines()
    start = next((i for i, l in enumerate(lines) if "תיאור" in l and "קוד" in l), 0)
    end = next((i for i, l in enumerate(lines) if "סה\"כ שורות" in l), len(lines))
    return "\n".join(re.sub(r"\s{2,}", "  ", l).strip() for l in lines[start + 1:end] if l.strip())


SERIAL_RE = re.compile(r"(?<![A-Z0-9])(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*\d)[A-Z0-9]{8,14}(?![A-Z0-9])")
ITEM_LINE_RE = re.compile(r"^-?[\d,]+(?:\.\d+)?\s{2,}-?[\d,]+(?:\.\d+)?\s{2,}")


def device_note(notes, row):
    """The note lines printed under this device's item line in the invoice."""
    items, cur = [], None
    for l in notes.splitlines():
        if ITEM_LINE_RE.match(l):
            cur = {"line": l, "note": []}
            items.append(cur)
        elif cur is not None:
            cur["note"].append(l)
    if not items:
        return ""
    amt = str(row.get("amount", "")).split(".")[0]
    codes = re.findall(r"\d{12,14}", row.get("name", ""))
    pick = next((i for i in items if any(cd in i["line"] for cd in codes)), None) \
        or next((i for i in items if i["line"].startswith(amt + " ")), None) or items[0]
    return " ".join(pick["note"])


def open_invoice_pdfs(c, docs, max_pages=12):
    """Read-only: open each document's PDF copy from העתקי מסמך, paging through the list."""
    p = c.page
    c.home()
    c.menu("מסמכים")
    c.tab("העתקי מסמך")
    time.sleep(4)
    need, got = list(dict.fromkeys(docs)), {}
    for _ in range(max_pages):
        for d in list(need):
            loc = p.locator(f"tr[data-row-key^='{d}#'] .anticon-file-pdf")
            if loc.count() == 0:
                continue
            p.evaluate("() => document.querySelectorAll('iframe').forEach(f => { if ((f.src||'').startsWith('blob:')) f.removeAttribute('src'); })")
            loc.first.click()
            time.sleep(1.5)
            try:
                got[d] = c.pdf_text(wait=25)
            except Exception as e:
                got[d] = f"ERROR {e}"
            need.remove(d)
            p.keyboard.press("Escape")
            time.sleep(1)
        if not need:
            break
        nxt = p.locator("li.ant-pagination-next:not(.ant-pagination-disabled)")
        if nxt.count() == 0:
            break
        nxt.first.click()
        time.sleep(2.5)
    return got, need


def serials_check(c, job):
    """For each device sold on the day, check that the invoice line notes hold an IMEI/serial."""
    days_back = int(job.get("days_back") or 0)
    steps = [dict(st) for st in RECIPES["sales"]]
    for st in steps:
        if "range" in st and days_back:
            st["days_back"] = days_back
    res = run_steps(c, steps)
    rows = next((x.get("rows", []) for x in res if x.get("pdf") == "sales"), [])
    devs = job.get("docs") and [r for r in rows if r.get("doc") in job["docs"]] or device_sales(rows)
    texts, missing = open_invoice_pdfs(c, [r["doc"] for r in devs])
    out = []
    for r in devs:
        txt = texts.get(r["doc"], "")
        notes = invoice_notes_text(txt) if txt and not txt.startswith("ERROR") else ""
        note = device_note(notes, r)
        imeis = IMEI_RE.findall(note)
        serial = SERIAL_RE.findall(note)
        warranty = " ".join(re.findall(r"[\u0590-\u05FF]+", note))
        out.append({"doc": r["doc"], "date": r.get("date"), "hour": r.get("hour"), "name": r.get("name"),
                    "amount": r.get("amount"), "found": bool(txt) and not txt.startswith("ERROR"),
                    "imei": imeis, "serial": serial, "warranty": warranty, "note": note[:300],
                    "ok": bool(imeis or serial), "notes": notes[:600]})
    day = (now().date() - dt.timedelta(days=days_back)).isoformat()
    bad = [o for o in out if not o["ok"]]
    publish(job.get("sensor", "serials"), f"{len(bad)} missing", {"devices": out, "report_date": day,
            "not_found": missing})
    log(f"serials: {len(out)} devices, {len(bad)} without serial")


def watch_general(c):
    res = run_steps(c, GENERAL_STEPS)
    text = next((x.get("text", "") for x in res if x.get("pdf") == "sales"), "")
    rows = [r for r in sales_rows(text) if r["code"] == "כללי"]
    try:
        seen = set(json.load(open(SEEN_FILE)))
    except Exception:
        seen = set()
    today = now().strftime("%d/%m/%Y")
    seen = {k for k in seen if k.startswith(today)}
    new = []
    for r in rows:
        key = f"{r['date']}|{r['doc']}|{r['name']}|{r['amount']}"
        if key not in seen:
            new.append(r)
            seen.add(key)
    if new:
        lines = ["⚠️ נמכר על קוד \"כללי\" (לא יורד מהמלאי):", ""]
        for i, r in enumerate(new, 1):
            q = "" if r["qty"] in ("1.00", "1") else f" × {r['qty'].rstrip('0').rstrip('.')}"
            lines.append(f"{i}. {r['name']}{q} — {r['amount']} ₪ (שעה {r['hour']}, מסמך {r['doc']})")
        lines += ["", "אם זה מוצר שיש לו קוד בקופה — כדאי לתקן את המכירה או את המלאי."]
        if tg_send("\n".join(lines)):
            json.dump(sorted(seen), open(SEEN_FILE, "w"))
    else:
        json.dump(sorted(seen), open(SEEN_FILE, "w"))
    publish("general_watch", now().strftime("%H:%M"), {"today_general": rows, "new": len(new)})


def watch_loop():
    last = None
    while True:
        try:
            n = now()
            wd = n.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
            hm = n.hour * 60 + n.minute
            open_ = (wd in (6, 0, 1, 2, 3) and 9 * 60 <= hm <= 19 * 60 + 40) or \
                    (wd == 4 and 9 * 60 <= hm <= 14 * 60 + 30)
            slot = (n.date(), hm // 30)
            if open_ and tg_conf().get("token") and slot != last and jobs.empty() and n.minute % 30 >= 5:
                last = slot
                jobs.put({"job": "watch_general"})
        except Exception:
            log(traceback.format_exc())
        time.sleep(60)


def main():
    log("Renly Agent started")
    status("idle")
    threading.Thread(target=stdin_loop, daemon=True).start()
    # reports are driven by the cloud scheduled tasks (stdin jobs); only the "כללי" watch runs here
    threading.Thread(target=watch_loop, daemon=True).start()
    while True:
        job = jobs.get()
        try:
            do_job(job)
        except Exception:
            log(traceback.format_exc())


if __name__ == "__main__":
    main()
