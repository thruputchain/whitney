"""One measurement contract for the auth tier.

Time-of-day `sar` parsing, rx Gbps, report-span picking, `summarize`
(arrival-time windows, for runs outside EC2) and the load validity checks.
For EC2 runs: epoch-based windows, `sadf -d` parsing, role-keyed summaries
(never keyed by IP), ENA counter deltas.

Units: sysstat's kB are 1024 bytes, so Gbps = kB/s * 1024 * 8 / 1e9.

Multi-server aggregation: busy cores and us/tx are
the mean over server hosts, peak rx is the highest over server hosts, load
p50/p99 are the worst over load hosts, load CPU is the sum over load hosts,
total tx/s is the sum over loads.
"""
from __future__ import annotations

import re

DEFAULT_NIC = "enp129s0f0np0"
SADF_DEV = "sadf -d -U {path} -- -n DEV"  # on the host; one epoch-second timestamp per sample
WINDOW_TRIM_S = 1.0  # measurement window: the loads' common window minus this at each end
# The loads start together (whitney-auth-load --start-at); a point whose load
# windows start further apart than this is invalid: total tx/s sums each
# load's own window, so staggered windows overstate it.
LOAD_START_SKEW_LIMIT_S = 0.1
LOAD_TX_LIMIT_GBPS = 24.0  # 80% of 30 Gbps
LOAD_CORES_LIMIT = 48.0
KB = 1024  # bytes in a sysstat kB
ENA_KEYS = ("bw_in_allowance_exceeded", "bw_out_allowance_exceeded",
            "pps_allowance_exceeded", "conntrack_allowance_exceeded")

def lscpu_field(doc: object, field: str) -> str | None:
    """A field of lscpu -J output ("Model name:", "CPU(s):"; entries may
    nest as children)."""
    if isinstance(doc, dict):
        if doc.get("field") == field and isinstance(doc.get("data"), str):
            return doc["data"]
        doc = list(doc.values())
    if isinstance(doc, list):
        for x in doc:
            if (found := lscpu_field(x, field)) is not None:
                return found
    return None


def lscpu_cpus(doc: object) -> int | None:
    """The CPU count of lscpu -J output, or None."""
    v = lscpu_field(doc, "CPU(s):")
    return int(v) if v is not None and v.isdigit() else None


Samples = list[tuple[float, float, float]]  # (epoch seconds, rx Gbps, tx Gbps)
Window = tuple[float, float]


# ---------- time-of-day sar, arrival-time windows ----------

def sar_seconds(f: list[str]) -> tuple[float | None, list[str]]:
    """Time of day in seconds from a sar data line's fields (AM/PM handled), and
    the fields without the time."""
    m = re.fullmatch(r"(\d\d):(\d\d):(\d\d)", f[0]) if f else None
    if not m:
        return None, f
    h, mi, s = (int(x) for x in m.groups())
    rest = f[1:]
    if rest and rest[0] in ("AM", "PM"):
        h = h % 12 + (12 if rest[0] == "PM" else 0)
        rest = rest[1:]
    return h * 3600 + mi * 60 + s, rest


def peak_rx_gbps(sar_text: str, nic: str, window: tuple[float, float] | None = None
                 ) -> float | None:
    """Peak receive rate of one interface from `sar -n DEV 1`, over the samples
    whose time of day is inside window (seconds since midnight)."""
    col = None
    peak = None
    for line in sar_text.splitlines():
        tokens = line.split()
        t, f = sar_seconds(tokens)
        if "rxkB/s" in tokens and "IFACE" in tokens:
            rest = f if t is not None else tokens
            col = rest.index("rxkB/s")
            continue
        if t is None or col is None or len(f) <= col or f[0] != nic:
            continue
        if window and not window[0] <= t <= window[1]:
            continue
        try:
            kb = float(f[col])
        except ValueError:
            continue
        peak = kb if peak is None else max(peak, kb)
    return None if peak is None else peak * 1024 * 8 / 1e9


def pick_span(reports: list[tuple[float, dict]], window: tuple[float, float] | None):
    """The first and last report line inside the window (all lines if window is
    None), or None if there are fewer than two."""
    inside = [r for t, r in reports if window is None or window[0] <= t <= window[1]]
    if len(inside) < 2:
        return None
    return inside[0], inside[-1]


def summarize(server_reports: dict[str, list[tuple[float, dict]]],
              load_results: dict[str, dict], addrs: dict[str, str],
              sar_text: dict[str, str] | None = None,
              window: tuple[float, float] | None = None, nic: str = DEFAULT_NIC,
              sar_window: tuple[float, float] | None = None) -> dict:
    """server_reports: server host -> (arrival time, report or stop record).
    load_results: load host -> load JSON. addrs: server host -> address the
    loads used (matches per_server[].server). window: arrival times that bound
    the report lines used."""
    txs_per_s = sum(r.get("txs_per_s", 0) for r in load_results.values())
    per_server = {}
    for host, reports in server_reports.items():
        span = pick_span([(t, r) for t, r in reports if r.get("event") in ("report", "stop")],
                         window)
        entry: dict = {"txs_per_s": sum(
            s["txs_per_s"] for r in load_results.values() for s in r.get("per_server", [])
            if s["server"] == addrs.get(host))}
        if span:
            first, last = span
            wall = last["wall_s"] - first["wall_s"]
            entry["report_span"] = {"first_wall_s": first["wall_s"], "last_wall_s": last["wall_s"]}
            entry["busy_cores"] = (last["cpu_s"] - first["cpu_s"]) / wall if wall > 0 else None
            if entry["busy_cores"] is not None and entry["txs_per_s"] > 0:
                entry["us_per_tx"] = entry["busy_cores"] * 1e6 / entry["txs_per_s"]
        else:
            entry["error"] = "fewer than two server reports inside the measurement window"
        entry["peak_rx_gbps"] = peak_rx_gbps((sar_text or {}).get(host, ""), nic, sar_window)
        entry["rx_interface"] = nic
        per_server[host] = entry
    loads = {h: {k: r.get(k) for k in ("txs_per_s", "p50_us", "p99_us", "load_cpu_s", "seconds")}
             for h, r in load_results.items()}
    return {
        "txs_per_s": txs_per_s,
        "per_server": per_server,
        "loads": loads,
        "load_cpu_s": sum(r.get("load_cpu_s", 0) for r in load_results.values()),
        "load_cpu_cores": sum(r["load_cpu_s"] / r["seconds"] for r in load_results.values()
                              if r.get("seconds", 0) > 0),
        "worst_load_p50_us": max((r.get("p50_us", 0) for r in load_results.values()), default=0),
        "worst_load_p99_us": max((r.get("p99_us", 0) for r in load_results.values()), default=0),
        "failed_txs": sum(r.get("failed_txs", 0) for r in load_results.values()),
    }


def load_result_failures(r: dict) -> list[str]:
    """What is wrong with one load's result JSON, without a host prefix."""
    out = []
    if r.get("error"):
        out.append(str(r["error"]))
    if r.get("failed_txs", 0):
        out.append(f"{r['failed_txs']} failed txs")
    if r.get("txs", 0) <= 0:
        out.append("no txs")
    return out


# ---------- epoch based, for EC2 ----------

def parse_sadf_dev(text: str) -> dict[str, list[tuple[float, float, float]]]:
    """`sadf -d -U FILE -- -n DEV` output: NIC -> [(epoch, rx Gbps, tx Gbps)].
    Rows are host;interval;epoch;IFACE;rxpck/s;txpck/s;rxkB/s;txkB/s;..."""
    out: dict[str, Samples] = {}
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        f = line.split(";")
        if len(f) < 8:
            continue
        try:
            t, rx, tx = float(f[2]), float(f[6]), float(f[7])
        except ValueError:
            continue
        out.setdefault(f[3], []).append((t, rx * KB * 8 / 1e9, tx * KB * 8 / 1e9))
    return out


def net_gbps(samples: Samples, window: Window) -> dict | None:
    """Peak and mean rx and tx Gbps over the samples whose epoch is inside
    window (inclusive). None if there are none."""
    inside = [s for s in samples if window[0] <= s[0] <= window[1]]
    if not inside:
        return None
    rx, tx = [s[1] for s in inside], [s[2] for s in inside]
    return {"peak_rx": max(rx), "mean_rx": sum(rx) / len(rx),
            "peak_tx": max(tx), "mean_tx": sum(tx) / len(tx)}


def _load_window(r: dict) -> Window | None:
    """A load's own [start, end] in UTC epoch seconds. A load that failed before
    its window was set has 0 and 0 (or no keys): no window."""
    try:
        a, b = float(r.get("window_start_unix") or 0), float(r.get("window_end_unix") or 0)
    except (TypeError, ValueError):
        return None
    return (a, b) if a > 0 and b > a else None


def load_start_skew(loads: dict[str, dict]) -> float | None:
    """Seconds between the first and the last load window start (to 1 us),
    over the loads that have a window; None if none has."""
    starts = [w[0] for r in loads.values() if (w := _load_window(r)) is not None]
    return round(max(starts) - min(starts), 6) if starts else None


def measurement_window(loads: dict[str, dict], trim_s: float = WINDOW_TRIM_S) -> Window | None:
    """The overlap of every load's window, trimmed at both ends. None if a load
    has no window, there are no loads, or nothing is left."""
    wins = [_load_window(r) for r in loads.values()]
    if not wins or any(w is None for w in wins):
        return None
    start = max(w[0] for w in wins) + trim_s
    end = min(w[1] for w in wins) - trim_s
    return (start, end) if end > start else None


def _unix(r: dict) -> float:
    """A server line's UTC epoch time; a line without one is never in a window."""
    return r.get("unix_s", float("-inf"))


def _in_window(records: list[dict], window: Window) -> list[dict]:
    return [r for r in records if r.get("event") in ("report", "stop")
            and window[0] <= _unix(r) <= window[1]]


def _is_load(role: str) -> bool:
    return role.startswith("authload")


def _role_samples(sar: dict[str, dict[str, Samples]], nics: dict[str, str],
                  role: str) -> Samples | None:
    nic = nics.get(role)
    return sar.get(role, {}).get(nic) if nic else None


def point_failures(servers: dict[str, list[dict]], loads: dict[str, dict],
                   unit_results: dict[str, str], sar: dict[str, dict[str, Samples]],
                   nics: dict[str, str]) -> list[str]:
    """Why a point is not valid, by role name. unit_results (role -> systemd
    Result) has one entry per started unit and defines the expected roles: each
    is checked even if it wrote nothing. Load roles start with "authload", server
    roles do not. servers: role -> server JSON lines; loads: role -> load
    result; sar: role -> parse_sadf_dev output; nics: role -> NIC name."""
    out = []
    for role, result in unit_results.items():
        if result != "success":
            out.append(f"{role}: unit failed ({result})")
        if _is_load(role):
            r = loads.get(role)
            if not r:
                out.append(f"{role}: no output")
                continue
            out += [f"{role}: {m}" for m in load_result_failures(r)]
            if r.get("abandoned"):
                out.append(f"{role}: abandoned (stuck calls make the totals unreliable)")
        else:
            recs = servers.get(role)
            if not recs:
                out.append(f"{role}: no output")
                continue
            events = [r.get("event") for r in recs]
            if "ready" not in events:
                out.append(f"{role}: no ready line")
            if "cache_miss" in events:
                out.append(f"{role}: cache_miss")
            if events[-1] != "stop":
                out.append(f"{role}: no final stop line")
            if any("unix_s" not in r for r in recs):
                out.append(f"{role}: line without unix_s")
    window = measurement_window({r: loads[r] for r in unit_results if _is_load(r) and r in loads})
    skew = load_start_skew({r: loads[r] for r in unit_results if _is_load(r) and r in loads})
    if skew is not None and skew > LOAD_START_SKEW_LIMIT_S:
        out.append(f"load start skew {skew:.3f} s is above {LOAD_START_SKEW_LIMIT_S:g} s")
    if window is None or any(_is_load(r) and r not in loads for r in unit_results):
        out.append("no window: the load windows are missing or do not overlap")
        window = None
    for role in unit_results:
        samples = _role_samples(sar, nics, role)
        if samples is None:
            out.append(f"{role}: no sar data for its NIC")
        elif window is not None and net_gbps(samples, window) is None:
            out.append(f"{role}: no sar samples in the window")
    if window is not None:
        for role in unit_results:
            if not _is_load(role) and servers.get(role) \
                    and len(_in_window(servers[role], window)) < 2:
                out.append(f"{role}: fewer than two reports in the window")
    return out


def _cpu_cores(r: dict) -> float | None:
    """A load's CPU cores, or None if its CPU seconds or run seconds are missing/null."""
    cpu, secs = r.get("load_cpu_s"), r.get("seconds")
    if not isinstance(cpu, (int, float)) or not isinstance(secs, (int, float)) or secs <= 0:
        return None
    return cpu / secs


def summarize_point(servers: dict[str, list[dict]], loads: dict[str, dict],
                    sar: dict[str, dict[str, Samples]], nics: dict[str, str],
                    addrs: dict[str, str], window: Window | None,
                    ena: dict[str, dict] | None = None) -> dict:
    """One point, keyed by role. servers/loads as in point_failures; sar: role ->
    parse_sadf_dev output; nics: role -> NIC name; addrs: server role -> the
    address the loads used (matches per_server[].server); ena: role -> ena_delta."""
    per_server = {}
    for role, recs in servers.items():
        e: dict = {"txs_per_s": sum(s["txs_per_s"] for r in loads.values()
                                    for s in r.get("per_server", [])
                                    if s["server"] == addrs.get(role))}
        span = pick_span([(_unix(r), r) for r in recs if r.get("event") in ("report", "stop")],
                         window) if window else None
        if span:
            first, last = span
            wall = last["wall_s"] - first["wall_s"]
            e["busy_cores"] = (last["cpu_s"] - first["cpu_s"]) / wall if wall > 0 else None
            if e["busy_cores"] is not None and e["txs_per_s"] > 0:
                e["us_per_tx"] = e["busy_cores"] * 1e6 / e["txs_per_s"]
        else:
            e["error"] = "fewer than two server reports inside the measurement window"
        net = net_gbps(sar.get(role, {}).get(nics.get(role, ""), []), window) if window else None
        e["peak_rx_gbps"] = net["peak_rx"] if net else None
        e["mean_rx_gbps"] = net["mean_rx"] if net else None
        e["rx_interface"] = nics.get(role)
        per_server[role] = e
    load_out = {}
    for role, r in loads.items():
        net = net_gbps(sar.get(role, {}).get(nics.get(role, ""), []), window) if window else None
        load_out[role] = {
            "txs_per_s": r.get("txs_per_s"),
            "cpu_cores": _cpu_cores(r),
            "peak_tx_gbps": net["peak_tx"] if net else None,
            "mean_tx_gbps": net["mean_tx"] if net else None,
            "p50_us": r.get("p50_us"), "p99_us": r.get("p99_us"),
            "tx_interface": nics.get(role)}

    def mean(key):
        v = [e[key] for e in per_server.values() if e.get(key) is not None]
        return sum(v) / len(v) if v else None

    def best(key, fn, rows):
        v = [e[key] for e in rows.values() if e.get(key) is not None]
        return fn(v) if v else None

    load_peak = best("peak_tx_gbps", max, load_out)
    cores = [e["cpu_cores"] for e in load_out.values() if e["cpu_cores"] is not None]
    gaps = [f"{role}: no {what}" for role, e in load_out.items()
            for what, key in (("tx Gbps", "peak_tx_gbps"), ("cpu figure", "cpu_cores"))
            if e[key] is None]
    if not load_out:
        gaps = ["no load hosts"]
    over = (load_peak is not None and load_peak > LOAD_TX_LIMIT_GBPS) or \
        any(c > LOAD_CORES_LIMIT for c in cores)
    reason = "; ".join(gaps) if gaps else None
    return {
        "txs_per_s": sum(r.get("txs_per_s", 0) for r in loads.values()),
        "per_server": per_server,
        "loads": load_out,
        "busy_cores_mean": mean("busy_cores"),
        "us_per_tx_mean": mean("us_per_tx"),
        "peak_rx_gbps_max": best("peak_rx_gbps", max, per_server),
        "load_cpu_cores": sum(cores) if len(cores) == len(load_out) else None,
        "peak_tx_gbps_max": load_peak,
        "worst_load_p50_us": max((r.get("p50_us", 0) for r in loads.values()), default=0),
        "worst_load_p99_us": max((r.get("p99_us", 0) for r in loads.values()), default=0),
        "failed_txs": sum(r.get("failed_txs", 0) for r in loads.values()),
        "load_start_skew_s": load_start_skew(loads),
        "ena": ena or {},
        "load_headroom": "not shown" if over or gaps else "shown",
        "load_headroom_reason": reason or ("a load host is over the limit" if over else None),
    }


def ena_delta(before: dict, after: dict) -> dict[str, int | None]:
    """Per-counter increase of the ENA allowance counters. None when a counter
    is missing from either side or went down (a reset)."""
    out: dict[str, int | None] = {}
    for k in ENA_KEYS:
        b, a = before.get(k), after.get(k)
        out[k] = a - b if isinstance(a, int) and isinstance(b, int) and a >= b else None
    return out
