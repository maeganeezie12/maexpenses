"""Bot-managed scheduled (recurring) expenses, stored in scheduled_expenses.json.

Each entry: {id, item, amount, category, freq, day, last_run}
  freq "daily"   — every day (day unused)
  freq "weekly"  — day = 0 (Mon) .. 6 (Sun)
  freq "monthly" — day = 1..31 (clamped to the month's last day)
last_run is the last date (ISO) that was logged, so days missed while the bot
was offline are caught up on the next run.
"""

import calendar
import json
import os
from datetime import date, timedelta

_STATE_FILE = os.path.join(os.path.dirname(__file__), "scheduled_expenses.json")

WEEKDAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _load() -> list:
    if not os.path.exists(_STATE_FILE):
        return []
    with open(_STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(entries: list):
    with open(_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(entries, f, indent=2)


def list_scheduled() -> list:
    return _load()


def add_scheduled(
    item: str, amount: float, category: str, freq: str, day: int | None, today: date, sub_category: str | None = None
) -> dict:
    entries = _load()
    next_id = max((e["id"] for e in entries), default=0) + 1
    entry = {
        "id": next_id,
        "item": item,
        "amount": amount,
        "category": category,
        "sub_category": sub_category,
        "freq": freq,
        "day": day,
        # Nothing before today is back-filled for a newly added schedule.
        "last_run": (today - timedelta(days=1)).isoformat(),
    }
    entries.append(entry)
    _save(entries)
    return entry


def remove_scheduled(entry_id: int) -> dict | None:
    entries = _load()
    removed = next((e for e in entries if e["id"] == entry_id), None)
    if removed:
        _save([e for e in entries if e["id"] != entry_id])
    return removed


def describe(entry: dict) -> str:
    if entry["freq"] == "daily":
        when = "every day"
    elif entry["freq"] == "weekly":
        when = f"every {WEEKDAY_NAMES[entry['day']]}"
    else:
        when = f"monthly on day {entry['day']}"
    cat = entry["category"] + (f" > {entry['sub_category']}" if entry.get("sub_category") else "")
    return f"#{entry['id']} {entry['item']} | ${entry['amount']:.2f} | {cat} | {when}"


def _is_due_on(entry: dict, d: date) -> bool:
    if entry["freq"] == "daily":
        return True
    if entry["freq"] == "weekly":
        return d.weekday() == entry["day"]
    last_day = calendar.monthrange(d.year, d.month)[1]
    return d.day == min(entry["day"], last_day)


def due_occurrences(today: date) -> list:
    """(entry, date) pairs not yet logged up to and including today. Caller
    must call mark_logged() after each successful sheet write."""
    out = []
    for e in _load():
        d = date.fromisoformat(e["last_run"]) + timedelta(days=1)
        while d <= today:
            if _is_due_on(e, d):
                out.append((e, d))
            d += timedelta(days=1)
    return out


def mark_logged(entry_id: int, d: date):
    entries = _load()
    for e in entries:
        if e["id"] == entry_id and d.isoformat() > e["last_run"]:
            e["last_run"] = d.isoformat()
    _save(entries)
