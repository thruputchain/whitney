"""Scaling chart from summary points."""
from __future__ import annotations

import math
import statistics
from collections.abc import Callable
from pathlib import Path

import matplotlib
import matplotlib.ticker

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from whitney.auth_results import NIC_GBPS  # noqa: E402
from whitney.results import Point  # noqa: E402

# Reference categorical slots 1 to 3 (blue, orange, green), fixed per storage mode.
COLORS = {"nvme": "#2a78d6", "tmpfs": "#eb6834", "ebs": "#1baf7a"}
_FALLBACK = ["#eda100"]
SURFACE, INK, INK2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e3e2de"


def x_label(indexer: bool) -> str:
    return f"Executor hosts (N) + {4 if indexer else 3} support hosts"


def _n(p: Point) -> int:
    return p.n


def _cores(p: Point) -> int:
    return p.cores or 0


def x_axis(points: list[Point]) -> tuple[Callable[[Point], int], str]:
    """(x of a point, axis label): hog-exec cores when the points vary in
    cores at one N, else N. With exec_per_l3 the label says so."""
    ns, cores = {p.n for p in points}, {p.cores for p in points}
    per_l3 = points[0].per_l3  # a group field: the same for every point
    if len(cores) <= 1:
        return _n, x_label(points[0].indexer) + (" (one hog-exec per L3)" if per_l3 else "")
    if len(ns) > 1:
        raise ValueError("points vary in both N and exec cores: chart one axis at a time "
                         "(results with one N, or with one core count)")
    if None in cores:
        raise ValueError("mixed runs: some points have an exec core limit and some do not")
    (n,) = ns
    if per_l3:
        return _cores, ("cores per executor host (one hog-exec per L3)" if n == 1 else
                        f"cores per executor host ({n} executor hosts, one hog-exec per L3)")
    return _cores, ("hog-exec cores (one executor host)" if n == 1
                    else f"hog-exec cores per executor host ({n} executor hosts)")


def scaling_chart(points_by_storage: dict[str, list[Point]], out: Path) -> None:
    """Write <out>.svg and <out>.png. Median line, min/max band, and a
    linear reference line, one series per storage. The x-axis is N, or the
    exec core count (see x_axis)."""
    allp = [p for ps in points_by_storage.values() for p in ps]
    if not allp:
        raise ValueError("no points to chart")
    if any(p.single_host for p in allp):
        raise ValueError("single-host runs are not charted: N is not a host count there; "
                         "use the summary table")
    if len({p.indexer for p in allp}) > 1:
        raise ValueError("mixed runs: differing fields: indexer")
    x, xlabel = x_axis(allp)
    plt.rcParams["svg.fonttype"] = "none"  # keep text as text
    plt.rcParams["font.family"] = "sans-serif"
    fig, ax = plt.subplots(figsize=(8, 4.8), facecolor=SURFACE)
    ax.set_facecolor(SURFACE)
    spare = iter(_FALLBACK)
    for i, (storage, pts) in enumerate(sorted(points_by_storage.items())):
        color = COLORS.get(storage) or next(spare)
        pts = sorted(pts, key=x)
        ok = [p for p in pts if p.samples > 0 and not math.isnan(p.median_tps)]
        if ok:
            _linear(ax, ok[0], [x(p) for p in pts], x, color, label=i == 0)
            # Line segments only join adjacent measured Ns; a failed N breaks the line.
            seg: list[Point] = []
            for p in pts:
                if p in ok:
                    seg.append(p)
                    continue
                _line(ax, seg, color, x=x)
                seg = []
            _line(ax, seg, color, label=storage, x=x)
            if len(points_by_storage) >= 2:  # one series needs no name
                last = ok[-1]
                ax.annotate(storage, (x(last), last.median_tps), xytext=(8, 0),
                            textcoords="offset points", va="center", color=INK2,
                            fontsize=10)
        for p in pts:
            if p.failed_runs:  # mark at the baseline; never interpolate
                ax.plot([x(p)], [0], marker="x", color=INK2, markersize=9,
                        markeredgewidth=2, linestyle="none", clip_on=False, zorder=5)
                what = f"{storage}: " if len(points_by_storage) >= 2 else ""
                ax.annotate(f"{what}{p.failed_runs} failed", (x(p), 0),
                            xytext=(0, 12), textcoords="offset points", ha="center",
                            color=INK2, fontsize=9)
    ax.set_xticks(sorted({x(p) for p in allp}))
    ax.set_xlabel(xlabel, color=INK2)
    ax.set_ylabel("ERC20 payments/sec", color=INK2)
    ax.set_ylim(bottom=0)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=INK2)
    fig.tight_layout()  # series are named at their line ends; no legend
    for ext in ("svg", "png"):
        fig.savefig(out.parent / f"{out.name}.{ext}", facecolor=SURFACE, dpi=150)
    plt.close(fig)


def _linear(ax, first: Point, xs: list[int], x: Callable[[Point], int], color: str,
            label: bool = True) -> None:
    """Dashed linear scaling from the smallest-x measured point: y0 × x / x0.
    label=False draws the line unnamed (the first series names it)."""
    x0, y0 = x(first), first.median_tps
    xs = [v for v in xs if v >= x0]
    ax.plot(xs, [y0 * v / x0 for v in xs], color=color, linewidth=1, linestyle="--",
            alpha=0.6, zorder=1)
    if label:
        ax.annotate("linear", (xs[-1], y0 * xs[-1] / x0), xytext=(8, 0),
                    textcoords="offset points", va="center", color=INK2, fontsize=9)


def _line(ax, seg: list[Point], color: str, label: str | None = None,
          x: Callable[[Point], int] = _n) -> None:
    if not seg:
        return
    xs = [x(p) for p in seg]
    ax.fill_between(xs, [p.min_tps for p in seg], [p.max_tps for p in seg],
                    color=color, alpha=0.18, linewidth=0)
    if len(seg) == 1:  # a lone point has no band area; show its range as a bar
        ax.vlines(xs[0], seg[0].min_tps, seg[0].max_tps, color=color, alpha=0.4, linewidth=4)
    ax.plot(xs, [p.median_tps for p in seg], color=color, linewidth=2,
            marker="o", markersize=8, markeredgecolor=SURFACE, markeredgewidth=2,
            label=label)


# ---- auth tier ---------------------------------------------------------------------

# Reference categorical slots 1 and 2 (blue, orange), fixed per signature scheme.
SCHEME_COLORS = {"ed25519": "#2a78d6", "mldsa65": "#eb6834"}
SCHEME_NAMES = {"ed25519": "Ed25519", "mldsa65": "ML-DSA-65"}


def _scheme_name(scheme: str) -> str:
    return SCHEME_NAMES.get(scheme, scheme)


def _panel_m(rows: list, scheme: str, keep: Callable) -> int | None:
    """The M of one scheme's panel: of its points that keep() takes, the M
    with the most; the largest tied M on a tie."""
    count: dict[int, int] = {}
    for r in rows:
        if r.scheme == scheme and keep(r):
            count[r.m] = count.get(r.m, 0) + 1
    if not count:
        return None
    most = max(count.values())
    tied = [m for m, c in count.items() if c == most]
    return max(tied)


def auth_panels(rows: list) -> tuple[int, int, dict[str, int | None], dict[str, int | None]]:
    """(N of the K panel, K of the N panel, each scheme's M in the K panel,
    and in the N panel). N: the smallest, K: the largest. M per scheme
    (_panel_m), never one M for all: an extra M of one scheme (for example
    [1, 64, 8]) must not blank another. For the shipped points: the K panel
    is N = 1 at M = 2, the N panel is K = 64 at M = 4. Points at other M are
    only in the table."""
    if not rows:
        raise ValueError("no points to chart")
    n0, k0 = min(r.n for r in rows), max(r.k for r in rows)
    schemes = sorted({r.scheme for r in rows})
    return (n0, k0, {s: _panel_m(rows, s, lambda r: r.n == n0) for s in schemes},
            {s: _panel_m(rows, s, lambda r: r.k == k0) for s in schemes})


def _loads(ms: dict[str, int | None]) -> str:
    vals = sorted({m for m in ms.values() if m is not None})
    if len(vals) == 1:
        return f"{vals[0]} load host{'s' if vals[0] != 1 else ''}"
    return "load hosts " + ", ".join(f"{_scheme_name(s)} {m}" for s, m in sorted(ms.items())
                                     if m is not None)


def auth_figure(rows: list):
    """The auth chart as a matplotlib Figure: left tx/s against K at one N,
    right tx/s against N at one K (see auth_panels). One series per scheme:
    the median line and the min/max band over reps, a dashed network cap of
    NIC_GBPS x N / (the scheme's mean server rx bytes per tx), and a mark
    at the baseline for each point with failed runs. A cap far above a
    panel's data stays off its y-axis, and a note in the panel gives its
    value. Artists carry gids "<scheme>-median", "-band", "-cap",
    "-cap-note", "-failed"."""
    n0, k0, mk, mn = auth_panels(rows)
    plt.rcParams["svg.fonttype"] = "none"  # keep text as text
    plt.rcParams["font.family"] = "sans-serif"
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8), facecolor=SURFACE)
    schemes = sorted({r.scheme for r in rows})
    spare = iter(_FALLBACK)
    colors = {s: SCHEME_COLORS.get(s) or next(spare, INK2) for s in schemes}
    panels = (
        (axes[0], lambda r: r.n == n0 and r.m == mk[r.scheme], lambda r: r.k,
         f"Server cores (K), {n0} auth host{'s' if n0 != 1 else ''}, {_loads(mk)}"),
        (axes[1], lambda r: r.k == k0 and r.m == mn[r.scheme], lambda r: r.n,
         f"Auth hosts (N), {k0} cores each, {_loads(mn)}"))
    for ax, pick, x, xlabel in panels:
        ax.set_facecolor(SURFACE)
        xs_all: set[int] = set()
        tops: list[float] = []  # band tops of the plotted points
        cap_lines: list[tuple[str, list[int], list[float], float]] = []
        failed_at: dict[int, int] = {}  # failed labels so far at each x: stacked
        for scheme in schemes:
            color, name = colors[scheme], _scheme_name(scheme)
            pts = sorted((r for r in rows if r.scheme == scheme and pick(r)), key=x)
            xs_all.update(x(p) for p in pts)
            ok = [p for p in pts if p.ok > 0 and not math.isnan(p.median_tps)]
            per_tx = [r.rx_bytes_per_tx for r in rows
                      if r.scheme == scheme and r.rx_bytes_per_tx is not None]
            if pts and per_tx:
                b = statistics.mean(per_tx)
                xs = [x(p) for p in pts]
                # N of each point (the K panel holds N fixed).
                caps = [NIC_GBPS * 1e9 / 8 * p.n / b for p in pts]
                ax.plot(xs, caps, color=color, linewidth=1, linestyle="--", alpha=0.6,
                        zorder=1, gid=f"{scheme}-cap")
                cap_lines.append((scheme, xs, caps, NIC_GBPS * 1e9 / 8 / b))
            tops += [p.max_tps for p in ok]
            seg: list = []
            for p in pts:  # a point without an ok run breaks the line
                if p in ok:
                    seg.append(p)
                    continue
                _auth_line(ax, seg, color, scheme, x)
                seg = []
            _auth_line(ax, seg, color, scheme, x)
            if ok and len(schemes) >= 2:  # one series needs no name
                last = ok[-1]
                ax.annotate(name, (x(last), last.median_tps), xytext=(8, 0),
                            textcoords="offset points", va="center", color=INK2, fontsize=10)
            failed = [p for p in pts if p.failed]
            if failed:  # marked at the baseline; never interpolated
                ax.plot([x(p) for p in failed], [0] * len(failed), marker="x", color=INK2,
                        markersize=9, markeredgewidth=2, linestyle="none", clip_on=False,
                        zorder=5, gid=f"{scheme}-failed")
                for p in failed:
                    what = f"{name}: " if len(schemes) >= 2 else ""
                    above = failed_at.get(x(p), 0)
                    failed_at[x(p)] = above + 1
                    ax.annotate(f"{what}{p.failed} failed", (x(p), 0),
                                xytext=(0, 12 + 12 * above), textcoords="offset points",
                                ha="center", color=INK2, fontsize=9)
        if xs_all:
            ax.set_xticks(sorted(xs_all))
        else:
            ax.text(0.5, 0.5, "no points", transform=ax.transAxes, ha="center", color=INK2)
        ax.set_xlabel(xlabel, color=INK2)
        ax.set_ylabel("Auth txs/sec", color=INK2)
        # The y-axis fits the data and the cap lines near it (at most 1.5
        # times the highest band). A cap far above the data stays drawn but
        # off the axis (the network was not near its limit there), and a
        # note names its value.
        near = [c for c in cap_lines if tops and max(c[2]) <= 1.5 * max(tops)]
        if tops:
            ax.set_ylim(0, 1.08 * max([*tops, *(max(c[2]) for c in near)]))
        else:
            ax.set_ylim(bottom=0)
        if near:  # named once, above the start of the lowest cap in view; the
            # cap grows with N (each auth host has its own NIC)
            _, xs, caps, _ = min(near, key=lambda c: c[2][0])
            ax.annotate(f"{NIC_GBPS:g} Gbps network cap per auth host", (xs[0], caps[0]),
                        xytext=(0, 6), textcoords="offset points", va="bottom", ha="left",
                        color=INK2, fontsize=9)
        top = ax.get_ylim()[1]
        far = [c for c in cap_lines if c not in near and max(c[2]) > top]
        for i, (scheme, _, _, per_host) in enumerate(far):
            ax.text(0.02, 0.97 - 0.06 * i,
                    f"{_scheme_name(scheme)} network cap ≈ {per_host:,.0f} tx/s per auth host, "
                    "off scale", transform=ax.transAxes, ha="left", va="top", color=INK2,
                    fontsize=9, gid=f"{scheme}-cap-note")
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=INK2)
    fig.tight_layout()  # series are named at their line ends; no legend
    return fig


def _auth_line(ax, seg: list, color: str, scheme: str, x: Callable) -> None:
    if not seg:
        return
    xs = [x(p) for p in seg]
    if len(seg) == 1:  # a lone point has no band area; show its range as a bar
        ax.vlines(xs[0], seg[0].min_tps, seg[0].max_tps, color=color, alpha=0.4, linewidth=4,
                  gid=f"{scheme}-band")
    else:
        ax.fill_between(xs, [p.min_tps for p in seg], [p.max_tps for p in seg],
                        color=color, alpha=0.18, linewidth=0, gid=f"{scheme}-band")
    ax.plot(xs, [p.median_tps for p in seg], color=color, linewidth=2,
            marker="o", markersize=8, markeredgecolor=SURFACE, markeredgewidth=2,
            gid=f"{scheme}-median")


def auth_scaling_chart(rows: list, out: Path) -> None:
    """Write <out>.svg and <out>.png (auth_figure)."""
    fig = auth_figure(rows)
    try:
        for ext in ("svg", "png"):
            fig.savefig(out.parent / f"{out.name}.{ext}", facecolor=SURFACE, dpi=150)
    finally:
        plt.close(fig)
