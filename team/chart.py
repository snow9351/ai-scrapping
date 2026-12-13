"""Daily bar chart as plain SVG (no JavaScript library). Rendered by templates/team/_chart.html."""
import math

W, H = 720, 200                  # viewBox size; the SVG scales to its container
LEFT, RIGHT, TOP, BOTTOM = 36, 8, 10, 24
RADIUS = 4                       # rounded data-end, square at the baseline
GAP = 2                          # surface gap between adjacent bars


def _nice_step(max_value: int, ticks: int = 4) -> int:
    if max_value <= ticks:
        return 1
    raw = max_value / ticks
    mag = 10 ** math.floor(math.log10(raw))
    return int(next(m * mag for m in (1, 2, 5, 10) if m * mag >= raw))


def _bar_path(x, y, w, base) -> str:
    r = min(RADIUS, w / 2, base - y)
    return (f"M{x:.1f},{base:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{base:.1f} Z")


def daily_bars(points) -> dict:
    """points: [(date, value), ...] oldest first -> geometry for the template."""
    n = len(points) or 1
    top = max([v for _, v in points] + [0])
    step = _nice_step(top)
    y_max = max(step, math.ceil(top / step) * step)
    plot_w, plot_h = W - LEFT - RIGHT, H - TOP - BOTTOM
    base = TOP + plot_h
    band = plot_w / n
    bar_w = max(2.0, min(band - GAP, 16))
    y = lambda v: base - v / y_max * plot_h  # noqa: E731

    bars = []
    for i, (day, value) in enumerate(points):
        x0 = LEFT + i * band
        bars.append({
            "hit_x": x0, "hit_w": band, "label": f"{day:%a %b %d}: {value} email{'s' if value != 1 else ''}",
            "path": _bar_path(x0 + (band - bar_w) / 2, y(value), bar_w, base) if value else None,
            "x_label": f"{day:%b %d}" if (n - 1 - i) % 7 == 0 else None, "x_mid": x0 + band / 2,
        })
    grid = [{"y": y(v), "label": v} for v in range(0, y_max + 1, step)]
    return {"w": W, "h": H, "left": LEFT, "right": W - RIGHT, "top": TOP, "base": base,
            "bars": bars, "grid": grid, "total": sum(v for _, v in points), "points": points}
