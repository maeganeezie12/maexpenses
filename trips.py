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
    return sorted(_load(), key=lambda t: t["start"])


def describe(trip: dict) -> str:
    s, e = date.fromisoformat(trip["start"]), date.fromisoformat(trip["end"])
    return f"#{trip['id']} {trip['name']} ({s.strftime('%d %b %Y')} – {e.strftime('%d %b %Y')})"


def _travel_expenses() -> list:
    out = []
    for row in sheets.get_out_rows_with_sub():
        if len(row) < 4 or not isinstance(row[0], (int, float)) or not isinstance(row[2], (int, float)):
            continue
        if str(row[3]).strip().lower() != TRAVEL_CATEGORY.lower():
            continue
        sub = str(row[4]).strip() if len(row) > 4 and row[4] not in ("", None) else ""
        out.append({"date": _SHEETS_EPOCH + timedelta(days=int(row[0])), "amount": float(row[2]), "sub": sub})
    return out


def year_for_option(option: str, today: date):
    """Calendar year for this/last/next, or None for all time."""
    if option == "all":
        return None
    return today.year + {"this": 0, "last": -1, "next": 1}[option]


def compute_year(year):
    """Per-trip Travel breakdown for one calendar year, or every trip when year is None.

    Returns (label, trip_blocks, unassigned_total). Each block is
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
    unassigned = sum(
        e["amount"] for i, e in enumerate(expenses) if i not in claimed and (year is None or e["date"].year == year)
    )
    return label, blocks, unassigned


def trip_days(trip: dict) -> int:
    return (date.fromisoformat(trip["end"]) - date.fromisoformat(trip["start"])).days + 1


def summary_caption(label: str, blocks: list, unassigned: float) -> str:
    grand_total = sum(b["total"] for b in blocks)
    lines = [f"Trip summary — {label}", f"Total travel spend: ${grand_total + unassigned:,.2f}"]
    for b in blocks:
        days = trip_days(b["trip"])
        lines.append(
            f"✈️ {b['trip']['name']}: ${b['total']:,.2f} over {days} day{'s' if days != 1 else ''} "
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

    label, blocks, unassigned = compute_year(year)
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
        names.append(f"{t['name']}\n{start.strftime('%b %Y')} · {days}d\n${b['total'] / days:,.0f}/day")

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
