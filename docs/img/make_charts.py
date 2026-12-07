"""Generate the static SVG charts used in the docs (measured values only)."""
from pathlib import Path

OUT = Path(__file__).parent
BLUE, GRAY, TEXT, TEXT2, GRID, SURF = "#257de0", "#9c9c9c", "#191919", "#666666", "#e6e6e6", "#ffffff"


def bars(name, title, subtitle, rows, vmax, unit, goal=None, note=""):
    W, left, right, top, bh, gap = 760, 250, 90, 78, 30, 30
    H = top + len(rows) * (bh + gap) + 56
    sx = lambda v: left + (W - left - right) * v / vmax
    s = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" '
         f'font-family="-apple-system,Segoe UI,Helvetica,Arial,sans-serif" role="img" aria-label="{title}">',
         f'<rect width="{W}" height="{H}" fill="{SURF}"/>',
         f'<text x="24" y="32" font-size="18" font-weight="600" fill="{TEXT}">{title}</text>',
         f'<text x="24" y="54" font-size="13" fill="{TEXT2}">{subtitle}</text>']
    for t in range(0, int(vmax) + 1, 20 if vmax > 50 else 2):
        x = sx(t)
        s.append(f'<line x1="{x:.1f}" y1="{top-8}" x2="{x:.1f}" y2="{H-44}" stroke="{GRID}" stroke-width="1"/>')
        s.append(f'<text x="{x:.1f}" y="{H-28}" font-size="11" fill="{TEXT2}" text-anchor="middle">{t}</text>')
    for i, (label, v, lo, hi, color) in enumerate(rows):
        y = top + i * (bh + gap)
        s.append(f'<text x="{left-12}" y="{y+bh/2+5}" font-size="13" fill="{TEXT}" text-anchor="end">{label}</text>')
        s.append(f'<path d="M{left},{y} H{sx(v)-4:.1f} Q{sx(v):.1f},{y} {sx(v):.1f},{y+4} V{y+bh-4} '
                 f'Q{sx(v):.1f},{y+bh} {sx(v)-4:.1f},{y+bh} H{left} Z" fill="{color}"><title>{label}: {v} {unit}</title></path>')
        if lo is not None:
            s.append(f'<line x1="{sx(lo):.1f}" y1="{y+bh+9}" x2="{sx(hi):.1f}" y2="{y+bh+9}" stroke="{TEXT}" stroke-width="1.5" opacity=".55"/>')
            s.append(f'<line x1="{sx(lo):.1f}" y1="{y+bh+5}" x2="{sx(lo):.1f}" y2="{y+bh+13}" stroke="{TEXT}" stroke-width="1.5" opacity=".55"/><line x1="{sx(hi):.1f}" y1="{y+bh+5}" x2="{sx(hi):.1f}" y2="{y+bh+13}" stroke="{TEXT}" stroke-width="1.5" opacity=".55"/>')
        s.append(f'<text x="{sx(v)-10:.1f}" y="{y+bh/2+5}" font-size="13" font-weight="600" fill="#ffffff" text-anchor="end">{v}</text>')
    if goal:
        x = sx(goal)
        s.append(f'<line x1="{x:.1f}" y1="{top-12}" x2="{x:.1f}" y2="{H-44}" stroke="{TEXT}" stroke-width="1.5" stroke-dasharray="5 4"/>')
        s.append(f'<text x="{x+4:.1f}" y="{top-16}" font-size="12" fill="{TEXT}">goal {goal}</text>')
    s.append(f'<text x="24" y="{H-8}" font-size="11" fill="{TEXT2}">{note}</text></svg>')
    (OUT / name).write_text("\n".join(s))


bars("slowest-agent.svg", "Slowest of four concurrent agents (tok/s, measured)",
     "3 agents on the M6 Mac + 1 on the M4 Mac via the router; bar = median, whisker below = range",
     [("Before tuning (4 waves)", 39.2, 37.1, 47.5, GRAY),
      ("Released config (6 waves)", 73.3, 60.2, 82.1, BLUE),
      ("15-min sustained, 16K (21 waves)", 63.6, 50.7, 63.6, BLUE)],
     100, "tok/s", goal=90,
     note="Sustained run: whisker = min to median (p10 52.3). Goal of 90 tok/s per agent was not met. Qwen4-35B-A3B oQ4e, Splash 1.7.7.")
bars("decode-share.svg", "Effect of --decode-share on the slowest agent (tok/s, measured)",
     "Four-agent waves, 2K and 16K prompts, M4 Mac at 16G experts; bar = median, whisker below = range",
     [("0.5 (upstream default)", 39.2, 37.1, 47.5, GRAY),
      ("2", 65.0, 53.4, 72.5, BLUE),
      ("4 (released)", 74.0, 59.5, 80.9, BLUE)],
     100, "tok/s", note="4 waves of 4 lanes per arm.")
