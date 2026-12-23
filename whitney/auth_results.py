"""Auth tier results: load auth run dirs from one or more sweeps, check that
they pool, and summarize them per scheme and point. Reads result files only.

Each auth run dir is one point ([N, K, M]) of one repetition. Its
summary.json (whitney.auth_summary.summarize_point) is keyed by role, never
by address, so a published (redacted) copy summarizes the same.

Pooling (per scheme, ok runs only): the archive and every load setting must
match (SETTINGS). Each repetition is one sample: the headline of a point is
the median of its ok runs' tx/s, the band their min and max. Failed runs are
counted and listed, never used.

Rerun rule: a failed repetition is rerun as a whole repetition (a fresh
cluster, every point) in a new sweep with repetitions = 1, and the report
leaves the old repetition out with exclude {(old sweep dir name, rep)}. More
ok runs of a point than the scenario's repetitions is an error.
"""
from __future__ import annotations

import csv
import json
import math
import re
import statistics
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from whitney.auth_summary import ENA_KEYS
from whitney.config import AuthPoint, Scenario, auth_points
from whitney.results import _load_run_scenario

NIC_GBPS = 30.0  # r8a.16xlarge network bandwidth: the chart's network cap
M_CHECK_LIMIT = 0.05  # more load hosts must not raise tx/s by more than 5%
M_CHECK_RATIO = 1.05  # the same as a ratio: M4 / M2 <= 1.05 passes (exactly 5% too)
# The load headroom check every scheme needs: the same N and K at M = 2 and
# M = 4, per repetition.
M_CHECK_PAIR = (AuthPoint(1, 64, 2), AuthPoint(1, 64, 4))
# Settings every ok run of one scheme must share. instance_types: the auth
# and authload entries.
SETTINGS = ("archive_sha256", "instance_types", "auth_batch", "auth_pattern", "auth_accounts",
            "auth_connections", "auth_in_flight", "auth_seconds", "auth_warmup")
_DIR = re.compile(r"-n(\d+)-c(\d+)-m(\d+)-r(\d+)$")
_STAMP = re.compile(r"^\d{8}-\d{4}")


@dataclass
class AuthRun:
    dir: Path
    sweep: str  # the sweep dir's name
    status: str  # "ok" | "failed" | "invalid" (ok, but no usable summary.json)
    scenario: Scenario
    point: AuthPoint
    rep: int
    archive_sha256: str = ""
    error: str | None = None
    summary: dict | None = None
    # The largest repetitions of the scheme's sweeps as loaded, before
    # --exclude (check_reps' limit). 0: not set; the run's own then.
    reps_limit: int = 0

    @property
    def scheme(self) -> str:
        return self.scenario.signature_scheme


@dataclass
class AuthRow:
    """One scheme and point. Measured columns are the median over the ok
    runs of each run's value, except p50/p99 and the ENA counters: the worst
    run. None where no ok run has the value."""
    scheme: str
    n: int
    k: int
    m: int
    ok: int
    failed: int
    median_tps: float
    min_tps: float
    max_tps: float
    per_rep: list[tuple[str, float]]  # (rep label, tx/s) of each ok run
    busy_cores: float | None = None  # mean over servers
    us_per_tx: float | None = None  # mean over servers
    server_rx_gbps: float | None = None  # highest server mean rx
    rx_bytes_per_tx: float | None = None  # all servers' mean rx bytes/s over tx/s
    load_tx_gbps: float | None = None  # highest load host mean tx
    load_cpu_cores: float | None = None  # summed over load hosts
    p50_us: float | None = None  # worst load host, worst run
    p99_us: float | None = None
    ena: dict[str, int | None] = field(default_factory=dict)  # summed over hosts, worst run
    headroom: str = "not shown"
    headroom_reasons: list[str] = field(default_factory=list)
    m_check: list[str] = field(default_factory=list)  # the paired M comparison
    failed_runs: list[tuple[str, str]] = field(default_factory=list)  # (run dir, why)


# ---- which runs ---------------------------------------------------------------------


def run_kind(run_dir: Path) -> str | None:
    """The kind in a run dir's scenario.resolved.toml ("exec" when it has
    none: exec runs from before kinds have none). None without the file (a
    run cut off before its inputs were written): its sweep's kind."""
    try:
        doc = tomllib.loads((run_dir / "scenario.resolved.toml").read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "exec"
    kind = doc.get("kind", "exec")
    return kind if isinstance(kind, str) else "exec"


def tree_kind(root: Path) -> str:
    """"auth" if every run dir under root is an auth run, else "exec". Both
    kinds under one root is an error. With no run dirs, the kind of the
    sweep's scenario: a run dir's scenario.resolved.toml (a run cut off
    before its status.json), else sweep.json (_sweep_kind)."""
    kinds = {k for f in root.rglob("status.json") if (k := run_kind(f.parent)) is not None}
    if not kinds:
        kinds = {run_kind(f.parent) for f in root.rglob("scenario.resolved.toml")}
    if len(kinds) > 1:
        raise ValueError(f"both exec and auth runs under {root}: summarize them apart")
    return kinds.pop() if kinds else _sweep_kind(root / "sweep.json")


REPO = Path(__file__).resolve().parents[1]


def _sweep_kind(path: Path) -> str:
    """The kind of a sweep from its sweep.json: the shipped scenario of its
    name, else its points ([N, K, M] for auth). "exec" if it says neither."""
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return "exec"
    if not isinstance(doc, dict):
        return "exec"
    name = doc.get("scenario")
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9._-]+", name):
        try:
            kind = tomllib.loads((REPO / "scenarios" / f"{name}.toml").read_text()).get("kind")
            if kind in ("auth", "exec"):
                return kind
        except (OSError, ValueError):
            pass
    order = doc.get("order")
    items = [x for rep in order for x in rep] if isinstance(order, list) and all(
        isinstance(rep, list) for rep in order) else []
    if items and all(isinstance(x, list) and len(x) == 3 for x in items):
        return "auth"
    return "exec"


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _read_summary(d: Path, p: AuthPoint) -> tuple[dict | None, str | None]:
    """An ok run's summary.json, or why it cannot be used."""
    try:
        doc = json.loads((d / "summary.json").read_text())
    except FileNotFoundError:
        return None, "no summary.json"
    except (OSError, ValueError):
        return None, "unreadable summary.json"
    if not isinstance(doc, dict):
        return None, "summary.json is not an object"
    if doc.get("point") != p._asdict():
        return None, f"summary.json point {doc.get('point')} is not the run dir's {list(p)}"
    if not (_num(doc.get("txs_per_s")) and doc["txs_per_s"] > 0):
        return None, "summary.json has no tx/s"
    return doc, None


def load_auth_runs(roots: list[Path],
                   exclude: Iterable[tuple[str, int]] = ()) -> list[AuthRun]:
    """Every auth run dir under roots (sweep dirs), ok and failed. exclude
    drops whole repetitions, as (sweep dir name, rep); each must match a run.
    A run sweep.json lists without a status.json (or without its run dir)
    is a failed run too, and so is a run dir without its scenario: an
    interrupt can land before a run writes them."""
    exclude = set(exclude)
    runs: list[AuthRun] = []
    seen: set[Path] = set()
    for root in roots:
        found = sorted(root.rglob("status.json"))
        entries = _sweep_entries(root)
        if not found and not entries:
            raise ValueError(f"no run dirs under {root}")
        mine: list[AuthRun] = []
        lost: list[tuple[Path, str]] = []  # (run dir, why), placed once a scenario is known
        for status_file in found:
            d = status_file.parent
            if d.resolve() in seen:
                raise ValueError(f"run dir given twice: {d}")
            seen.add(d.resolve())
            if run_kind(d) is None:
                lost.append((d, "no scenario.resolved.toml"))
            else:
                mine.append(_load_one(d))
        names = {r.dir.name for r in mine} | {d.name for d, _ in lost}
        for name in entries:
            if name not in names:
                d = root / name
                lost.append((d, "no status.json" if d.is_dir() else "no run dir"))
        own = {d: _own_scenario(d) for d, _ in lost}
        # The sweep's scenario: an ok run's, else any surviving run dir's.
        fallback = mine[0].scenario if mine else next((x for x in own.values() if x), None)
        placed = []
        for d, why in lost:  # by its own scenario, else by the sweep's
            s = own[d] or fallback
            if s is None:
                raise ValueError(f"{root}: no run has its scenario, so its failed runs "
                                 f"cannot be placed: {', '.join(d.name for d, _ in lost)}")
            placed.append(_failed_run(d, why, s))
        mine += placed
        runs += mine
    # A sweep is known by its dir name (labels, --exclude): two dirs with one
    # name could be two clusters passing as one (a false M pair).
    dirs: dict[str, set[Path]] = {}
    for r in runs:
        dirs.setdefault(r.sweep, set()).add(r.dir.parent.resolve())
    for name, where in sorted(dirs.items()):
        if len(where) > 1:
            raise ValueError(f"two sweep dirs named {name}: "
                             + ", ".join(str(w) for w in sorted(where)) + ": rename one")
    for sweep, rep in sorted(exclude):
        if not any((r.sweep, r.rep) == (sweep, rep) for r in runs):
            raise ValueError(f"--exclude {sweep}:{rep} matches no run")
    # The rerun limit: the original sweep's repetitions, also when every
    # one of its reps is excluded (the reruns have repetitions = 1).
    limit: dict[str, int] = {}
    for r in runs:
        limit[r.scheme] = max(limit.get(r.scheme, 0), r.scenario.repetitions)
    for r in runs:
        r.reps_limit = limit[r.scheme]
    return [r for r in runs if (r.sweep, r.rep) not in exclude]


def _sweep_entries(root: Path) -> list[str]:
    """The run dir names sweep.json lists (none without a sweep.json)."""
    try:
        doc = json.loads((root / "sweep.json").read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        raise ValueError(f"{root / 'sweep.json'}: unreadable: {e}") from None
    entries = doc.get("runs") if isinstance(doc, dict) else None
    out = []
    for e in entries if isinstance(entries, list) else []:
        name = e.get("run_dir") if isinstance(e, dict) else None
        if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9._-]+", name)
                and _DIR.search(name) and name not in (".", "..")):
            raise ValueError(f"{root / 'sweep.json'}: a run entry has no run dir name: {e!r}")
        out.append(name)
    return out


def _own_scenario(d: Path) -> Scenario | None:
    """The auth scenario of run dir d (its scenario.resolved.toml), or None
    when it has none that reads as an auth scenario."""
    if run_kind(d) != "auth":
        return None
    try:
        return _load_run_scenario(d / "scenario.resolved.toml")[0]
    except ValueError:
        return None


def _failed_run(d: Path, why: str, s: Scenario) -> AuthRun:
    """A run that left no status.json or no scenario: failed, with its
    sweep's scenario (s) and the point and rep of its dir name."""
    m = _DIR.search(d.name)
    if not m:
        raise ValueError(f"auth run dir name has no -n<N>-c<K>-m<M>-r<rep> suffix: {d}")
    p = AuthPoint(*(int(x) for x in m.groups()[:3]))
    if p not in auth_points(s):
        raise ValueError(f"point {list(p)} is not in the scenario's auth_points: {d}")
    return AuthRun(d, d.parent.name, "failed", s, p, int(m.group(4)), "", why)


def _load_one(d: Path) -> AuthRun:
    if run_kind(d) != "auth":
        raise ValueError(f"not an auth run (kind is not \"auth\"): {d}")
    m = _DIR.search(d.name)
    if not m:
        raise ValueError(f"auth run dir name has no -n<N>-c<K>-m<M>-r<rep> suffix: {d}")
    s, _ = _load_run_scenario(d / "scenario.resolved.toml")
    p = AuthPoint(*(int(x) for x in m.groups()[:3]))
    if p not in auth_points(s):
        raise ValueError(f"point {list(p)} is not in the scenario's auth_points: {d}")
    try:
        doc = json.loads((d / "status.json").read_text())
    except ValueError:  # cut off mid-write: count it, never drop it
        doc = {"status": "failed", "error": "unreadable status.json"}
    status = doc.get("status") if isinstance(doc, dict) else None
    if status not in ("ok", "failed"):
        raise ValueError(f"{d / 'status.json'}: bad status {status!r}")
    sha_file = d / "archive.sha256"
    sha = sha_file.read_text().strip() if sha_file.is_file() else ""
    error, summary = doc.get("error"), None
    if status == "ok":
        summary, why = _read_summary(d, p)
        if why:
            status, error = "invalid", why
    return AuthRun(d, d.parent.name, status, s, p, int(m.group(4)), sha, error, summary)


# ---- pooling checks -----------------------------------------------------------------


def _setting(r: AuthRun, name: str):
    if name == "archive_sha256":
        return r.archive_sha256
    if name == "instance_types":
        t = r.scenario.instance_types
        return f"auth {t.get('auth')}, authload {t.get('authload')}"
    return getattr(r.scenario, name)


def check_consistency(runs: list[AuthRun]) -> None:
    """Within a scheme, every ok run shares SETTINGS. The error lists, for
    each differing setting, the runs with each value."""
    problems = []
    for scheme in sorted({r.scheme for r in runs}):
        ok = [r for r in runs if r.scheme == scheme and r.status == "ok"]
        for name in SETTINGS:
            by: dict[str, list[str]] = {}
            for r in ok:
                by.setdefault(json.dumps(_setting(r, name)), []).append(r.dir.name)
            if len(by) > 1:
                problems.append(f"{scheme}: ok runs differ in {name}: " + "; ".join(
                    f"{v} in {', '.join(names)}" for v, names in sorted(by.items())))
    if problems:
        raise ValueError("mixed runs:\n" + "\n".join(problems))


def check_reps(runs: list[AuthRun]) -> None:
    """No point has more ok runs than the scheme's repetitions (the largest
    in its sweeps, excluded reps included: a rerun sweep has repetitions = 1)."""
    problems = []
    for scheme in sorted({r.scheme for r in runs}):
        mine = [r for r in runs if r.scheme == scheme]
        reps = max(max(r.reps_limit, r.scenario.repetitions) for r in mine)
        by: dict[AuthPoint, list[AuthRun]] = {}
        for r in mine:
            if r.status == "ok":
                by.setdefault(r.point, []).append(r)
        for p, rs in sorted(by.items()):
            if len(rs) > reps:
                problems.append(f"{scheme} {list(p)}: {len(rs)} ok runs, more than repetitions "
                                f"({reps}): " + ", ".join(r.dir.name for r in rs))
    if problems:
        raise ValueError("\n".join(problems) + "\nA rerun repetition replaces a failed one: "
                         "leave the old one out with --exclude <sweep dir>:<rep>")


# ---- summary ------------------------------------------------------------------------


def _label(r: AuthRun, many_sweeps: bool) -> str:
    if not many_sweeps:
        return f"r{r.rep}"
    m = _STAMP.match(r.sweep)
    return f"{m.group(0) if m else r.sweep}-r{r.rep}"


def _run_values(sm: dict) -> dict:
    """One ok run's values from its summary.json; None where it has none."""
    servers = sm.get("per_server") if isinstance(sm.get("per_server"), dict) else {}
    loads = sm.get("loads") if isinstance(sm.get("loads"), dict) else {}
    rx = [e.get("mean_rx_gbps") if isinstance(e, dict) else None for e in servers.values()]
    tx = [e.get("mean_tx_gbps") if isinstance(e, dict) else None for e in loads.values()]
    rx_ok = bool(rx) and all(_num(v) for v in rx)
    tx_ok = bool(tx) and all(_num(v) for v in tx)
    total = sm["txs_per_s"]
    ena: dict[str, int | None] = {}
    deltas = sm.get("ena") if isinstance(sm.get("ena"), dict) else {}
    for key in ENA_KEYS:
        vals = [d.get(key) if isinstance(d, dict) else None for d in deltas.values()]
        ena[key] = sum(vals) if vals and all(_num(v) for v in vals) else None

    def num(key):
        v = sm.get(key)
        return v if _num(v) else None
    return {
        "tps": total,
        "busy_cores": num("busy_cores_mean"),
        "us_per_tx": num("us_per_tx_mean"),
        "server_rx_gbps": max(rx) if rx_ok else None,
        "rx_bytes_per_tx": sum(rx) * 1e9 / 8 / total if rx_ok else None,
        "load_tx_gbps": max(tx) if tx_ok else None,
        "load_cpu_cores": num("load_cpu_cores"),
        "p50_us": num("worst_load_p50_us"),
        "p99_us": num("worst_load_p99_us"),
        "ena": ena,
    }


def _median(values: list) -> float | None:
    v = [x for x in values if x is not None]
    return statistics.median(v) if v else None


def _worst(values: list) -> float | None:
    """The largest value; None if any run lacks it (a missing value must not
    read as a small one)."""
    return max(values) if values and all(v is not None for v in values) else None


def _first_line(text: str | None) -> str:
    lines = (text or "").strip().splitlines()
    return lines[0] if lines else "no error recorded"


def summarize_auth(runs: list[AuthRun]) -> list[AuthRow]:
    """One AuthRow per scheme and point, sorted by scheme, N, K, M. Checks
    the runs pool first (check_consistency, check_reps)."""
    check_consistency(runs)
    check_reps(runs)
    # A scheme's reps are labelled r<rep>, or <sweep stamp>-r<rep> when they
    # come from more than one sweep.
    many = {s: len({r.sweep for r in runs if r.scheme == s}) > 1 for s in {r.scheme for r in runs}}
    cells: dict[tuple[str, AuthPoint], list[AuthRun]] = {}
    for r in runs:
        cells.setdefault((r.scheme, r.point), []).append(r)
    rows: list[AuthRow] = []
    oks: dict[tuple[str, AuthPoint], list[AuthRun]] = {}
    for (scheme, p), rs in sorted(cells.items()):
        rs = sorted(rs, key=lambda r: (r.sweep, r.rep))
        ok = [r for r in rs if r.status == "ok"]
        oks[(scheme, p)] = ok
        vals = [_run_values(r.summary) for r in ok]
        tpss = [v["tps"] for v in vals]
        nan = math.nan
        row = AuthRow(
            scheme=scheme, n=p.n, k=p.k, m=p.m, ok=len(ok), failed=len(rs) - len(ok),
            median_tps=statistics.median(tpss) if tpss else nan,
            min_tps=min(tpss) if tpss else nan, max_tps=max(tpss) if tpss else nan,
            per_rep=[(_label(r, many[scheme]), v["tps"]) for r, v in zip(ok, vals)],
            **{k: _median([v[k] for v in vals]) for k in (
                "busy_cores", "us_per_tx", "server_rx_gbps", "rx_bytes_per_tx",
                "load_tx_gbps", "load_cpu_cores")},
            p50_us=_worst([v["p50_us"] for v in vals]),
            p99_us=_worst([v["p99_us"] for v in vals]),
            ena={key: _worst([v["ena"][key] for v in vals]) for key in ENA_KEYS},
            failed_runs=[(r.dir.name, ("invalid: " if r.status == "invalid" else "")
                          + _first_line(r.error)) for r in rs if r.status != "ok"])
        if not ok:
            row.headroom_reasons.append("no ok runs")
        for r in ok:
            if r.summary.get("load_headroom") != "shown":
                why = r.summary.get("load_headroom_reason") or "no load headroom evidence"
                row.headroom_reasons.append(f"{_label(r, many[scheme])}: {why}")
        rows.append(row)
    _m_checks(rows, oks, many)
    for row in rows:
        row.headroom = "not shown" if row.headroom_reasons else "shown"
    return rows


def _m_checks(rows: list[AuthRow], oks: dict, many: dict[str, bool]) -> None:
    """The reverse load check, per repetition (same sweep and rep: the same
    cluster). Pairs: M_CHECK_PAIR whenever a scheme has either point (a
    missing one is no evidence), and every two M of one (N, K). If the
    larger M is more than M_CHECK_RATIO times the smaller in a pair, or a
    rep has one point ok and not the other, or there is no paired rep, both
    points' load headroom is not shown."""
    by = {(r.scheme, AuthPoint(r.n, r.k, r.m)): r for r in rows}
    pairs: list[tuple[str, AuthPoint, AuthPoint]] = []
    for scheme in sorted({r.scheme for r in rows}):
        lo, hi = M_CHECK_PAIR
        if (scheme, lo) in by or (scheme, hi) in by:
            pairs.append((scheme, lo, hi))
        mine = sorted(p for s, p in by if s == scheme)
        pairs += [(scheme, a, b) for a in mine for b in mine
                  if (a.n, a.k) == (b.n, b.k) and a.m < b.m and (a, b) != M_CHECK_PAIR]
    for scheme, lo, hi in pairs:
        # Keyed by the sweep dir itself, not its name: the same cluster.
        lo_runs = {(r.dir.parent.resolve(), r.rep): r for r in oks.get((scheme, lo), [])}
        hi_runs = {(r.dir.parent.resolve(), r.rep): r for r in oks.get((scheme, hi), [])}
        both = sorted(set(lo_runs) & set(hi_runs))
        alone = sorted(set(lo_runs) ^ set(hi_runs))
        name = f"M={hi.m} vs M={lo.m}"
        label = {**{k: _label(r, many[scheme]) for k, r in lo_runs.items()},
                 **{k: _label(r, many[scheme]) for k, r in hi_runs.items()}}
        unpaired = ", ".join(f"{label[k]} (no M={lo.m if k in hi_runs else hi.m})"
                             for k in alone)
        why: list[str] = []
        if not both:
            text = f"{name}: no paired reps"
            why.append(f"no paired reps of M={hi.m} and M={lo.m}")
        else:
            ratios = [(label[k], hi_runs[k].summary["txs_per_s"] / lo_runs[k].summary["txs_per_s"])
                      for k in both]
            text = (f"{name}, paired reps (limit +{M_CHECK_LIMIT:.0%}): "
                    + ", ".join(f"{lb} {x - 1:+.2%}" for lb, x in ratios))
            if alone:
                why.append(f"unpaired reps of M={hi.m} and M={lo.m}: "
                           + ", ".join(label[k] for k in alone))
            why += [f"M={hi.m} is {x - 1:+.2%} above M={lo.m} in {lb} "
                    f"(limit +{M_CHECK_LIMIT:.0%})" for lb, x in ratios if x > M_CHECK_RATIO]
        if alone:
            text += f"; unpaired: {unpaired}"
        for p in (lo, hi):
            row = by.get((scheme, p))
            if row is not None:
                row.m_check.append(text)
                row.headroom_reasons += why


_COLS = ("scheme", "n", "k", "m", "ok_runs", "failed_runs", "median_tps", "min_tps", "max_tps",
         "per_rep_tps", "busy_cores", "us_per_tx", "server_rx_gbps", "rx_bytes_per_tx",
         "load_tx_gbps", "load_cpu_cores", "worst_p50_us", "worst_p99_us", "ena_bw_in",
         "ena_bw_out", "ena_pps", "ena_conntrack", "load_headroom")


def _row(r: AuthRow) -> list[str]:
    def f(x: float | None, digits: int) -> str:
        return "" if x is None or math.isnan(x) else f"{x:.{digits}f}"

    def i(x: int | None) -> str:
        return "" if x is None else str(x)
    return [r.scheme, str(r.n), str(r.k), str(r.m), str(r.ok), str(r.failed),
            f(r.median_tps, 1), f(r.min_tps, 1), f(r.max_tps, 1),
            ";".join(f"{label}={v:.1f}" for label, v in r.per_rep),
            f(r.busy_cores, 2), f(r.us_per_tx, 1), f(r.server_rx_gbps, 2),
            f(r.rx_bytes_per_tx, 0), f(r.load_tx_gbps, 2), f(r.load_cpu_cores, 2),
            f(r.p50_us, 1), f(r.p99_us, 1), *(i(r.ena.get(k)) for k in ENA_KEYS), r.headroom]


def write_auth_summary(rows: list[AuthRow], path: Path) -> None:
    """Write <path>.csv and <path>.md."""
    with open(path.parent / (path.name + ".csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(_COLS)
        w.writerows(_row(r) for r in rows)
    lines = ["| " + " | ".join(_COLS) + " |", "|" + "---|" * len(_COLS)]
    lines += ["| " + " | ".join(c or "-" for c in _row(r)) + " |" for r in rows]

    def point(r: AuthRow) -> str:
        return f"{r.scheme} [{r.n}, {r.k}, {r.m}]"
    hidden = [f"- {point(r)}: {'; '.join(r.headroom_reasons)}" for r in rows
              if r.headroom != "shown"]
    if hidden:
        lines += ["", "Load headroom not shown:", "", *hidden]
    checks = list(dict.fromkeys(f"- {r.scheme} N={r.n} K={r.k}: {c}"
                                for r in rows for c in r.m_check))
    if checks:
        lines += ["", "Load host comparison:", "", *checks]
    failed = [f"- {name}: {why}" for r in rows for name, why in r.failed_runs]
    if failed:
        lines += ["", "Failed runs (not used):", "", *failed]
    (path.parent / (path.name + ".md")).write_text("\n".join(lines) + "\n")
