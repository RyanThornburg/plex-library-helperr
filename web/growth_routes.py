"""growth_routes.py - Library → Growth: the library's size over time per root folder,
what each month added, and when each disk fills at the current rate. From the snapshots
web.growth takes. The charts are svg drawn here: the CSP allows no inline scripts, and
an svg's geometry is markup, not style"""

import math
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from web.growth import (
    month_end,
    INTERVAL,
    LABELS,
    MONTHS_SHOWN,
    RATE_WINDOW,
    STATUS_SETTING,
    GrowthSync,
    Month,
    Report,
    load_report,
)
from web.jobs import utc_now
from web.routes import missing_connections, templates
from web.status import size
from web.sync import sync_status

router = APIRouter()

# a disk filling within these many days is a warning, within the second a problem
SOON_DAYS = 365
VERY_SOON_DAYS = 90
TB = 1024**4
GB = 1024**3


def growth_sync(request: Request) -> GrowthSync:
    return request.app.state.growth


# ---------------------------------------------------------------------------
# charts
# ---------------------------------------------------------------------------

# drawn about as wide as it shows on a desktop, so its 12px text stays near 12px
WIDTH = 1100
HEIGHT = 260
LEFT = 64
RIGHT = 16
TOP = 12
BOTTOM = 28
BAR_MAX = 24
GAP = 2
RADIUS = 4


def nice_step(span: float, ticks: int = 4) -> float:
    """a 1, 2 or 5 times a power of ten step giving about `ticks` gridlines over span"""
    if span <= 0:
        return 1.0
    raw = span / ticks
    power = 10.0 ** math.floor(math.log10(raw))
    for factor in (1, 2, 5, 10):
        if raw <= factor * power:
            return factor * power
    return 10 * power


def unit_for(largest: float) -> tuple[float, str]:
    return (TB, "TB") if abs(largest) >= TB else (GB, "GB")


def tick_label(value: float, unit: float, name: str) -> str:
    amount = value / unit
    text = f"{amount:,.0f}" if amount == int(amount) else f"{amount:,.1f}"
    return f"{text} {name}"


def month_end_day(day: date) -> int:
    return month_end(day).day


def month_label(day: date, year: bool = True) -> str:
    return day.strftime("%b %Y" if year else "%b")


@dataclass
class Chart:
    width: int = WIDTH
    height: int = HEIGHT
    # (y, label) gridlines, the baseline among them
    y_ticks: list[tuple[float, str]] = field(default_factory=list)
    # (x, label) under the plot
    x_ticks: list[tuple[float, str]] = field(default_factory=list)
    baseline: float = 0.0
    # the line chart's paths: estimated and measured parts, and the area under both
    estimated_path: str = ""
    measured_path: str = ""
    area_path: str = ""
    end: tuple[float, float, str] | None = None
    # bars: (path, estimated, tooltip)
    bars: list[tuple[str, bool, str]] = field(default_factory=list)
    # hover columns: (x, width, tooltip)
    hits: list[tuple[float, float, str]] = field(default_factory=list)

    @property
    def plot_left(self) -> int:
        return LEFT

    @property
    def plot_right(self) -> int:
        return self.width - RIGHT


def _scale(low: float, high: float) -> tuple[float, float, float]:
    """a tick step and the axis range rounded out to it, always holding 0"""
    low, high = min(low, 0.0), max(high, 0.0)
    # the step is nice in the unit the labels use (10 TB, not 9.1)
    unit, _ = unit_for(max(abs(low), abs(high)))
    step = nice_step((high - low) / unit or 1.0) * unit
    bottom = (low // step) * step
    top = -((-high) // step) * step
    if top == bottom:
        top = bottom + step
    return step, bottom, top


def _y(value: float, bottom: float, top: float) -> float:
    plot = HEIGHT - TOP - BOTTOM
    return round(TOP + plot * (1 - (value - bottom) / (top - bottom)), 1)


def _ticks(step: float, bottom: float, top: float) -> list[tuple[float, str]]:
    unit, name = unit_for(max(abs(bottom), abs(top)))
    ticks = []
    value = bottom
    while value <= top + step / 2:
        ticks.append((_y(value, bottom, top), tick_label(value, unit, name)))
        value += step
    return ticks


def _year_ticks(days: list[date], xs: list[float]) -> list[tuple[float, str]]:
    """a label at each January (or the first point), thinned to fit"""
    marks = [(x, str(d.year)) for i, (d, x) in enumerate(zip(days, xs)) if d.month == 1 or i == 0]
    if len(days) <= 24:
        marks = [(x, month_label(d, d.month == 1 or i == 0)) for i, (d, x) in enumerate(zip(days, xs)) if i % 3 == 0]
    keep = max(1, -(-len(marks) // 10))
    return marks[::keep]


def size_chart(months: list[Month]) -> Chart | None:
    """the library's size at each month's end, the estimated past dashed"""
    if len(months) < 2:
        return None
    chart = Chart()
    step, bottom, top = _scale(0.0, max(m.size for m in months))
    chart.y_ticks = _ticks(step, bottom, top)
    chart.baseline = _y(0.0, bottom, top)
    span = chart.plot_right - chart.plot_left
    xs = [round(chart.plot_left + span * i / (len(months) - 1), 1) for i in range(len(months))]
    ys = [_y(m.size, bottom, top) for m in months]
    points = [f"{x},{y}" for x, y in zip(xs, ys)]
    first_measured = next((i for i, m in enumerate(months) if not m.estimated), None)
    if first_measured is None:
        chart.estimated_path = "M" + " L".join(points)
    elif first_measured == 0:
        chart.measured_path = "M" + " L".join(points)
    else:
        # the dashed part runs into the first measured point, so the line is unbroken
        chart.estimated_path = "M" + " L".join(points[: first_measured + 1])
        chart.measured_path = "M" + " L".join(points[first_measured:])
    chart.area_path = (
        f"M{xs[0]},{chart.baseline} L" + " L".join(points) + f" L{xs[-1]},{chart.baseline} Z"
    )
    chart.end = (xs[-1], ys[-1], size(months[-1].size))
    chart.x_ticks = _year_ticks([m.end for m in months], xs)
    width = span / (len(months) - 1)
    for x, m in zip(xs, months):
        note = " (estimated)" if m.estimated else ""
        chart.hits.append((round(x - width / 2, 1), round(width, 1), f"{month_label(m.end)}: {size(m.size)}{note}"))
    return chart


def _bar_path(x: float, w: float, base: float, end: float) -> str:
    """a column from the baseline to end, its data end rounded, square at the baseline"""
    r = min(RADIUS, w / 2, abs(base - end))
    if end <= base:  # up
        return (
            f"M{x},{base} V{end + r} Q{x},{end} {x + r},{end} H{x + w - r} "
            f"Q{x + w},{end} {x + w},{end + r} V{base} Z"
        )
    return (
        f"M{x},{base} V{end - r} Q{x},{end} {x + r},{end} H{x + w - r} "
        f"Q{x + w},{end} {x + w},{end - r} V{base} Z"
    )


def added_chart(months: list[Month]) -> Chart | None:
    """what each of the last MONTHS_SHOWN months added (below the line: shrank)"""
    shown = [m for m in months if m.added is not None][-MONTHS_SHOWN:]
    if not shown:
        return None
    chart = Chart()
    values = [m.added or 0 for m in shown]
    step, bottom, top = _scale(min(values), max(values))
    chart.y_ticks = _ticks(step, bottom, top)
    chart.baseline = _y(0.0, bottom, top)
    span = chart.plot_right - chart.plot_left
    slot = span / len(shown)
    w = round(min(BAR_MAX, slot - GAP), 1)
    xs = []
    for i, m in enumerate(shown):
        x = round(chart.plot_left + slot * i + (slot - w) / 2, 1)
        xs.append(x + w / 2)
        end = _y(m.added or 0, bottom, top)
        note = " (estimated)" if m.estimated else " so far" if i == len(shown) - 1 and m.end.day != month_end_day(m.end) else ""
        tip = f"{month_label(m.end)}: {'+' if (m.added or 0) >= 0 else '-'}{size(abs(m.added or 0))}{note}"
        if end != chart.baseline:
            chart.bars.append((_bar_path(x, w, chart.baseline, end), m.estimated, tip))
        chart.hits.append((round(chart.plot_left + slot * i, 1), round(slot, 1), tip))
    chart.x_ticks = _year_ticks([m.end for m in shown], xs)
    return chart


# ---------------------------------------------------------------------------
# pages
# ---------------------------------------------------------------------------


def level(days_left: int | None) -> str:
    if days_left is None:
        return ""
    if days_left <= VERY_SOON_DAYS:
        return "bad"
    return "warn" if days_left <= SOON_DAYS else ""


def how_long(days: int) -> str:
    """days as the unit a person would say"""
    if days < 60:
        return f"{days} day{'s' if days != 1 else ''}"
    if days < 730:
        return f"{round(days / 30.4)} months"
    years = days / 365.25
    return f"{years:.1f} years" if years < 10 else f"{years:.0f} years"


def report_dict(r: Report) -> dict[str, Any]:
    return {
        "size_bytes": r.size,
        "items": r.items,
        "files": r.files,
        "measured_since": r.measured_since.isoformat() if r.measured_since else None,
        "estimated_since": r.estimated_since.isoformat() if r.estimated_since else None,
        "root_folders": [
            {
                "arr": root.arr,
                "path": root.path,
                "current": root.current,
                "items": root.items,
                "files": root.files,
                "size_bytes": root.size,
                "change_30d_bytes": root.change_30d,
                "change_365d_bytes": root.change_365d,
            }
            for root in r.roots
        ],
        "months": [
            {
                "end": m.end.isoformat(),
                "size_bytes": m.size,
                "added_bytes": m.added,
                "estimated": m.estimated,
            }
            for m in r.months
        ],
        "disks": [
            {
                "disk": f.disk,
                "arrs": f.arrs,
                "free_bytes": f.free,
                "total_bytes": f.total,
                "bytes_per_day": round(f.rate) if f.rate else None,
                "basis": f.basis,
                "days_left": f.days_left,
            }
            for f in r.forecasts
        ],
    }


@router.get("/library/growth", response_class=HTMLResponse)
def growth_page(request: Request) -> HTMLResponse:
    r = load_report(request.app.state.engine, utc_now().date())
    return templates.TemplateResponse(
        request,
        "growth.html",
        {
            "user": request.state.user,
            "status": sync_status(request.app.state.engine, STATUS_SETTING),
            "syncing": growth_sync(request).running,
            "missing": ["Radarr or Sonarr"]
            if len(missing_connections(request, "radarr", "sonarr")) == 2
            else [],
            "report": r,
            "size_chart": size_chart(r.months),
            "added_chart": added_chart(r.months),
            "level": level,
            "how_long": how_long,
            "size": size,
            "LABELS": LABELS,
            "interval_hours": int(INTERVAL.total_seconds() // 3600),
            "rate_days": RATE_WINDOW.days,
            "months_shown": MONTHS_SHOWN,
        },
    )


@router.post("/library/growth/sync")
def sync_now(request: Request) -> RedirectResponse:
    growth_sync(request).sync_now()
    return RedirectResponse("/library/growth", status_code=303)


@router.get("/api/library/growth")
def api_growth(request: Request) -> JSONResponse:
    status = sync_status(request.app.state.engine, STATUS_SETTING)
    r = load_report(request.app.state.engine, utc_now().date())
    return JSONResponse(
        {
            "synced_at": status.finished_at.isoformat() if status.finished_at else None,
            "sync_error": status.error,
            **report_dict(r),
        }
    )
