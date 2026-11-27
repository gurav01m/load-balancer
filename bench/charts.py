"""SVG charts for the benchmark, drawn by hand so we need no plotting library."""

TEXT, MUTED, GRID = "#1f2328", "#656d76", "#d0d7de"
BACKEND_COLORS = ["#2f81f7", "#a371f7", "#f0883e"]


def svg_document(width: int, height: int, parts: list[str]) -> str:
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'font-family="system-ui, sans-serif" font-size="12">',
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>',
        *parts,
        "</svg>",
    ])


def bar_chart(parts: list[str], x0: int, title: str, values: dict[str, float], color: str,
              fmt: str = ".0f", chart_w: int = 250) -> None:
    """One vertical bar chart: a bar per label, value printed on top."""
    y0, chart_h = 50, 220
    top = max(values.values()) * 1.2
    parts.append(f'<text x="{x0}" y="28" font-size="14" font-weight="600" fill="{TEXT}">{title}</text>')
    for t in range(5):
        y = y0 + chart_h - chart_h * t / 4
        parts.append(f'<line x1="{x0}" x2="{x0 + chart_w}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        parts.append(f'<text x="{x0 - 6}" y="{y + 4:.1f}" text-anchor="end" fill="{MUTED}">{top * t / 4:{fmt}}</text>')
    slot = chart_w / len(values)
    for i, (label, value) in enumerate(values.items()):
        bar_h = chart_h * value / top
        x = x0 + i * slot + slot * 0.2
        y = y0 + chart_h - bar_h
        middle = x + slot * 0.3
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{slot * 0.6:.1f}" height="{bar_h:.1f}" fill="{color}" rx="2"/>')
        parts.append(f'<text x="{middle:.1f}" y="{y - 6:.1f}" text-anchor="middle" font-weight="600" '
                     f'fill="{TEXT}">{value:{fmt}}</text>')
        parts.append(f'<text x="{middle:.1f}" y="{y0 + chart_h + 18}" text-anchor="middle" fill="{TEXT}">{label}</text>')


def algorithms_svg(algos: dict, backend_names: list[str], slow_backend: str) -> str:
    """Experiment 1: throughput, average latency, and where the requests went."""
    short = {"round_robin": "round robin", "weighted": "weighted", "least_connections": "least conn."}
    parts: list[str] = []
    bar_chart(parts, 50, "Throughput, req/s (higher is better)",
              {short[a]: r["throughput"] for a, r in algos.items()}, "#2da44e")
    bar_chart(parts, 400, "Average latency, ms (lower is better)",
              {short[a]: r["avg"] for a, r in algos.items()}, "#cf222e")

    x1, bar_w, y0 = 730, 320, 50  # horizontal stacked bars: share of requests per backend
    parts.append(f'<text x="{x1}" y="28" font-size="14" font-weight="600" fill="{TEXT}">Where the requests went</text>')
    for i, (algorithm, r) in enumerate(algos.items()):
        y = y0 + 24 + i * 60
        parts.append(f'<text x="{x1}" y="{y - 6}" fill="{TEXT}">{short[algorithm]}</text>')
        x = x1
        for name, color in zip(backend_names, BACKEND_COLORS):
            share = r["served_by"].get(name, 0) / r["requests"]
            w = bar_w * share
            parts.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="26" fill="{color}"/>')
            if share >= 0.08:
                parts.append(f'<text x="{x + w / 2:.1f}" y="{y + 17}" text-anchor="middle" fill="#ffffff">{share:.0%}</text>')
            x += w
    for j, (name, color) in enumerate(zip(backend_names, BACKEND_COLORS)):
        y = y0 + 210 + j * 18
        label = f"{name} ({'slow, 200 ms' if name == slow_backend else 'fast, 20 ms'})"
        parts.append(f'<rect x="{x1}" y="{y}" width="10" height="10" fill="{color}"/>')
        parts.append(f'<text x="{x1 + 16}" y="{y + 9}" fill="{TEXT}">{label}</text>')
    return svg_document(1080, 320, parts)


def scaling_svg(keep_alive: dict, workers: dict) -> str:
    """Experiments 3 and 4: connection reuse, and more worker processes."""
    parts: list[str] = []
    bar_chart(parts, 70, "Connection reuse: throughput, req/s",
              {label: r["throughput"] for label, r in keep_alive.items()}, "#2f81f7", chart_w=390)
    bar_chart(parts, 560, "Worker processes: throughput, req/s",
              {label: r["throughput"] for label, r in workers.items()}, "#2da44e", chart_w=390)
    return svg_document(1000, 300, parts)
