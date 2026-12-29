"""Logged trips (name + start/end date) and the per-trip Travel breakdown.

Trips live in trips.json. A trip belongs to the calendar year of its start
date. Its spend is every "Travel"-category expense in the out sheet dated
between start and end (inclusive), grouped by sub category (column E).
"""

import io
import json
import os
import re
from datetime import date, datetime, timedelta

import sheets
from utils import today_local

_STATE_FILE = os.path.join(os.path.dirname(__file__), "trips.json")
_SHEETS_EPOCH = date(1899, 12, 30)
TRAVEL_CATEGORY = "Travel"
NO_SUB = "(no sub category)"


def _load() -> list:
    if not os.path.exists(_STATE_FILE):
        return []
    with open(_STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(trips: list):
    with open(_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(trips, f, indent=2)


def parse_date(text: str, today: date):
    """YYYY-MM-DD, DD/MM/YYYY, DD/MM/YY or DD/MM (current year). None if invalid."""
    text = text.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
            return datetime.strptime(text, "%Y-%m-%d").date()
        m = re.fullmatch(r"(\d{1,2})/(\d{1,2})(?:/(\d{2}|\d{4}))?", text)
        if m:
            year = today.year if not m.group(3) else int(m.group(3))
            if year < 100:
                year += 2000
            return date(year, int(m.group(2)), int(m.group(1)))
    except ValueError:
        pass
    return None


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3, "apr": 4, "april": 4,
    "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MON = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_TOKEN = re.compile(
    r"(?P<iso>\d{4}-\d{1,2}-\d{1,2})"
    r"|(?P<slash>\d{1,2}/\d{1,2}(?:/\d{2,4})?)"
    r"|(?P<dm>\d{1,2})(?:st|nd|rd|th)?\s+(?P<dmon>" + _MON + r")\b(?:,?\s+(?P<dmy>\d{4})\b)?"
    r"|\b(?P<mon>" + _MON + r")\s+(?P<md>\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(?P<mdy>\d{4})\b)?",
    re.IGNORECASE,
)


def _token_to_parts(m):
    """-> (day, month, year_or_None) or None if not a real date."""
    if m.group("iso"):
        y, mo, d = (int(x) for x in m.group("iso").split("-"))
        return d, mo, y
    if m.group("slash"):
        parts = [int(x) for x in m.group("slash").split("/")]
        year = None
        if len(parts) == 3:
            year = parts[2] + 2000 if parts[2] < 100 else parts[2]
        return parts[0], parts[1], year
    if m.group("dm"):
        return int(m.group("dm")), _MONTHS[m.group("dmon").lower()], int(m.group("dmy")) if m.group("dmy") else None
    return int(m.group("md")), _MONTHS[m.group("mon").lower()], int(m.group("mdy")) if m.group("mdy") else None


def parse_trip_text(text: str, today: date | None = None):
    """"Japan 25 dec to 30 dec", "Japan 5/3 12/3/2026", "Ski dec 28 - jan 3 2027", ...
    -> (name, start, end) or None. One date = a day trip. A date with no year means the current year; if
    only one side has a year the other follows it, and a range that would end
    before it starts rolls the end (or start) over the year boundary."""
    default_year = (today or today_local()).year
    matches = list(_DATE_TOKEN.finditer(text))
    if len(matches) not in (1, 2):
        return None
    first = _token_to_parts(matches[0])
    # One date only = a day trip (start and end are the same day).
    (d1, m1, y1), (d2, m2, y2) = first, (_token_to_parts(matches[1]) if len(matches) == 2 else first)
    ys, ye = y1 or y2 or default_year, y2 or y1 or default_year
    try:
        start, end = date(ys, m1, d1), date(ye, m2, d2)
        if end < start:
            if y2 is None:
                end = date(ye + 1, m2, d2)
            elif y1 is None:
                start = date(ys - 1, m1, d1)
    except ValueError:
        return None
    if end < start:
        return None
    name = text[: matches[0].start()].strip(" ,-:")
    name = re.sub(r"\s+(from|on)$", "", name, flags=re.IGNORECASE).strip()
    return name, start, end


def add_trip(name: str, start: date, end: date) -> dict:
    trips = _load()
    trip = {
        "id": max((t["id"] for t in trips), default=0) + 1,
        "name": name,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    trips.append(trip)
    _save(trips)
    return trip


def remove_trip(trip_id: int):
    trips = _load()
    removed = next((t for t in trips if t["id"] == trip_id), None)
    if removed:
        _save([t for t in trips if t["id"] != trip_id])
    return removed


def list_trips() -> list:
    return sorted(_load(), key=lambda t: (t["start"], t["end"], t["id"]))


def describe(trip: dict) -> str:
    s, e = date.fromisoformat(trip["start"]), date.fromisoformat(trip["end"])
    return f"#{trip['id']} {trip['name']} ({s.strftime('%d %b %Y')} – {e.strftime('%d %b %Y')})"


def _travel_expenses() -> list:
    out = []
    for sheet_row, row in enumerate(sheets.get_out_rows_with_sub(), start=2):
        if len(row) < 4 or not isinstance(row[0], (int, float)) or not isinstance(row[2], (int, float)):
            continue
        if str(row[3]).strip().lower() != TRAVEL_CATEGORY.lower():
            continue
        sub = str(row[4]).strip() if len(row) > 4 and row[4] not in ("", None) else ""
        out.append(
            {
                "date": _SHEETS_EPOCH + timedelta(days=int(row[0])),
                "item": str(row[1]),
                "amount": float(row[2]),
                "sub": sub,
                "row": sheet_row,
            }
        )
    return out


def year_for_option(option: str, today: date):
    """Calendar year for this/last/next, or None for all time."""
    if option == "all":
        return None
    return today.year + {"this": 0, "last": -1, "next": 1}[option]


def compute_year(year):
    """Per-trip Travel breakdown for one calendar year, or every trip when year is None.

    Returns (label, trip_blocks, unassigned_expenses) — the last is the list of
    Travel expenses in the range that fall outside every trip's dates. Each block is
    {trip, by_sub: {sub: amount}, total}. Overlapping trips: an expense dated in
    the overlap goes to the earlier-starting trip, so nothing is counted twice.
    """
    label = "all time" if year is None else str(year)
    trips = [t for t in list_trips() if year is None or date.fromisoformat(t["start"]).year == year]
    expenses = _travel_expenses()
    claimed = set()
    blocks = []
    for t in trips:
        start, end = date.fromisoformat(t["start"]), date.fromisoformat(t["end"])
        by_sub: dict = {}
        for i, e in enumerate(expenses):
            if i not in claimed and start <= e["date"] <= end:
                claimed.add(i)
                key = e["sub"] or NO_SUB
                by_sub[key] = by_sub.get(key, 0.0) + e["amount"]
        blocks.append({"trip": t, "by_sub": by_sub, "total": sum(by_sub.values())})
    unassigned = [
        e for i, e in enumerate(expenses) if i not in claimed and (year is None or e["date"].year == year)
    ]
    return label, blocks, unassigned


def trip_days(trip: dict) -> int:
    return (date.fromisoformat(trip["end"]) - date.fromisoformat(trip["start"])).days + 1


def summary_caption(label: str, blocks: list, unassigned: float) -> str:
    grand_total = sum(b["total"] for b in blocks)
    lines = [f"Trip summary — {label}", f"Total travel spend: ${grand_total + unassigned:,.2f}"]
    for b in blocks:
        days = trip_days(b["trip"])
        lines.append(
            f"✈️ #{b['trip']['id']} {b['trip']['name']}: ${b['total']:,.2f} over {days} day{'s' if days != 1 else ''} "
            f"(${b['total'] / days:,.2f}/day)"
        )
    lines.append(f"Trips total: ${grand_total:,.2f}")
    if unassigned:
        lines.append(f"Travel spend outside any trip: ${unassigned:,.2f}")
    return "\n".join(lines)


def render_trip_chart(year):
    """Stacked bar chart: one bar per trip, split by sub category (grey = no
    sub category, still counted). Returns (png BytesIO, caption), or (None,
    message) when there is nothing to draw."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from analytics import _CATEGORY_COLOR, _GRIDLINE, _INK_PRIMARY, _INK_SECONDARY, _OTHER_COLOR, _PALETTE_HEX, _SURFACE

    label, blocks, unassigned_items = compute_year(year)
    unassigned = sum(e["amount"] for e in unassigned_items)
    if not blocks:
        return None, f"No trips logged for {label}. Add one with /trip add <name> <start> <end>."
    if not any(b["total"] for b in blocks):
        return None, summary_caption(label, blocks, unassigned) + "\n\nNo Travel expenses fall within these trips' dates."

    # Stack order: biggest sub category overall at the bottom; grey on top.
    sub_totals: dict = {}
    for b in blocks:
        for sub, amt in b["by_sub"].items():
            sub_totals[sub] = sub_totals.get(sub, 0.0) + amt
    subs = sorted((s for s in sub_totals if s != NO_SUB), key=lambda s: -sub_totals[s])
    if NO_SUB in sub_totals:
        subs.append(NO_SUB)

    # Same sub category = same colour in every bar. Names matching a main
    # category reuse that category's colour; the rest cycle the palette.
    spare = [c for c in _PALETTE_HEX if c not in _CATEGORY_COLOR.values()] + list(_PALETTE_HEX)
    colors, used = {}, 0
    for sub in subs:
        if sub == NO_SUB:
            colors[sub] = _OTHER_COLOR
        elif sub in _CATEGORY_COLOR:
            colors[sub] = _CATEGORY_COLOR[sub]
        else:
            colors[sub] = spare[used % len(spare)]
            used += 1

    names = []
    for b in blocks:
        t = b["trip"]
        start = date.fromisoformat(t["start"])
        days = trip_days(t)
        names.append(f"#{t['id']} {t['name']}\n{start.strftime('%b %Y')} · {days}d\n${b['total'] / days:,.0f}/day")

    width = max(6.5, 1.4 * len(blocks) + 3.5)
    fig, ax = plt.subplots(figsize=(width, 5.2), dpi=150)
    fig.patch.set_facecolor(_SURFACE)
    ax.set_facecolor(_SURFACE)

    xs = range(len(blocks))
    bottoms = [0.0] * len(blocks)
    max_total = max(b["total"] for b in blocks)
    for sub in subs:
        vals = [b["by_sub"].get(sub, 0.0) for b in blocks]
        ax.bar(xs, vals, bottom=bottoms, width=0.6, color=colors[sub], edgecolor=_SURFACE, linewidth=1, label=sub)
        for x, v, bot in zip(xs, vals, bottoms):
            if v >= max_total * 0.04:
                ax.text(x, bot + v / 2, f"${v:,.0f}", ha="center", va="center", fontsize=7, color="white")
        bottoms = [bot + v for bot, v in zip(bottoms, vals)]
    for x, total in zip(xs, bottoms):
        ax.text(x, total + max_total * 0.015, f"${total:,.0f}", ha="center", va="bottom", fontsize=8,
                fontweight="bold", color=_INK_PRIMARY)

    ax.set_xticks(list(xs))
    ax.set_xticklabels(names, fontsize=8, color=_INK_SECONDARY)
    ax.set_ylim(0, max_total * 1.12)
    ax.yaxis.set_major_formatter(lambda v, _: f"${v:,.0f}")
    ax.tick_params(axis="y", labelsize=8, colors=_INK_SECONDARY, length=0)
    ax.tick_params(axis="x", length=0)
    ax.grid(axis="y", color=_GRIDLINE, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(_GRIDLINE)
    total_travel = sum(b["total"] for b in blocks) + unassigned
    ax.set_title(
        f"Trip spend by sub category — {label}  ·  total travel ${total_travel:,.0f}",
        fontsize=11, color=_INK_PRIMARY, loc="left", pad=12,
    )
    ax.legend(loc="upper left", bbox_to_anchor=(1.01, 1), frameon=False, fontsize=8, labelcolor=_INK_SECONDARY)

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_SURFACE)
    plt.close(fig)
    buf.seek(0)
    return buf, summary_caption(label, blocks, unassigned)


def unassigned_message(year):
    """Travel expenses in the range dated outside every trip, so they can be
    added to a trip (/trip add) or recategorized. None when there are none."""
    label, _, items = compute_year(year)
    if not items:
        return None
    items = sorted(items, key=lambda e: e["date"])
    lines = [f"Travel expenses outside any trip — {label} (${sum(e['amount'] for e in items):,.2f}):"]
    for e in items:
        sub = f" | {e['sub']}" if e["sub"] else ""
        lines.append(f"• {e['date'].strftime('%d %b %Y')} | {e['item']} | ${e['amount']:,.2f}{sub} (row {e['row']})")
    text = "\n".join(lines)
    if len(text) > 3900:  # Telegram's 4096-char limit
        text = text[:3900].rsplit("\n", 1)[0] + "\n…and more (see the out sheet)."
    return text + "\n\nAdd a trip covering these dates with /trip add."
