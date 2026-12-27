# -*- coding: utf-8 -*-
"""Orchestrator: compose the register's layers into ready-to-send reports.

One entry point per cadence so a scheduled task just calls a function:
  - daily_report   : exceptions + sequence gaps + cash reconciliation
                     + under-pricing  (suspects-only by default)
  - weekly_report  : per-employee trends over the window
  - monthly_report : inventory-shrinkage audit

Each returns {"text", "send"} where `send` says whether there is anything worth
sending (so the quiet "only surface suspects" mode stays quiet on clean days).
"""

from . import exceptions as ex
from . import pricing as pr
from . import trends as tr
from . import inventory as iv


def daily_report(rows, date=None, receipts_text=None, sales_rows=None,
                 baseline=None, suspects_only=True, title="דוח קופה"):
    """rows: parsed 'העתקי מסמך' documents (exceptions.parse_pages).
    sales_rows + baseline (optional): enable the under-pricing check.
    date: dd/mm/yyyy; defaults to the latest business date in rows.
    """
    date = date or ex.latest_business_date(rows)
    result = ex.detect_exceptions(ex.rows_on(rows, date) if date else rows, today=date)

    up_flags = []
    if baseline and sales_rows:
        up_flags = pr.detect_underpricing(sales_rows, baseline, day=date)

    has = ex.has_suspects(result) or bool(up_flags)

    text = ex.report_text(result, date, title=title,
                          receipts_text=receipts_text, rows=rows)
    if up_flags:
        text += "\n\n" + pr.underpricing_report(up_flags)

    if suspects_only and not has:
        return {"text": "", "send": False, "result": result}
    return {"text": text, "send": True, "result": result,
            "underpricing": up_flags}


def weekly_report(daily_history, window_label, min_sales=10, suspects_only=True):
    """daily_history: [{"date","result"}] of detect_exceptions outputs."""
    res = tr.rank(daily_history, min_sales=min_sales)
    send = bool(res["watch"]) or not suspects_only
    return {"text": tr.report_text(res, window_label) if send else "",
            "send": send, "result": res}


def monthly_report(inventory_items, cycle_label, history_by_cycle=None,
                   exclude_codes=(), suspects_only=True):
    """inventory_items: per-item dicts (see inventory.detect_shrinkage).
    history_by_cycle (optional): {cycle: [flags]} for persistence across cycles.
    """
    flags = iv.detect_shrinkage(inventory_items, exclude_codes=exclude_codes)
    persistent = None
    if history_by_cycle is not None:
        hb = dict(history_by_cycle)
        hb[cycle_label] = flags
        persistent = iv.persistent_shrinkage(hb)
    send = bool(flags) or not suspects_only
    return {"text": iv.report_text(flags, cycle_label, persistent=persistent) if send else "",
            "send": send, "flags": flags, "persistent": persistent}
