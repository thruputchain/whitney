"""The auth tier measurement contract."""
from __future__ import annotations

import json
import time

import pytest

from whitney import auth_summary as au
from whitney.auth_summary import (ena_delta, measurement_window, net_gbps, parse_sadf_dev,
                                  point_failures, summarize_point)

def report(wall, cpu, event="report"):
    return json.dumps({"event": event, "wall_s": wall, "cpu_s": cpu, "db_lookups": 64,
                       "threads": 100})


def load_json(addrs, txs=10_000_000, seconds=10.0, **kw):
    r = {"servers": addrs, "txs": txs, "failed_txs": 0, "seconds": seconds,
         "txs_per_s": txs / seconds, "p50_us": 100.0, "p99_us": 900.0, "load_cpu_s": 120.0,
         "abandoned": False, "error": "",
         "per_server": [{"server": a, "txs": txs // len(addrs),
                         "txs_per_s": txs / seconds / len(addrs)} for a in addrs]}
    r.update(kw)
    return json.dumps(r)


# ---------- arrival-time windows (time-of-day sar) ----------

def test_summary_from_reports():
    reports = {"srv0": [(0.0, json.loads(report(10, 300))),
                        (1.0, json.loads(report(20, 760)))]}
    loads = {"load0": json.loads(load_json(["10.0.0.3:7700"]))}
    s = au.summarize(reports, loads, {"srv0": "10.0.0.3:7700"})
    assert s["txs_per_s"] == 1_000_000
    assert s["per_server"]["srv0"]["busy_cores"] == 46.0
    assert s["per_server"]["srv0"]["us_per_tx"] == 46.0
    assert s["per_server"]["srv0"]["txs_per_s"] == 1_000_000
    assert s["load_cpu_cores"] == 12.0


def test_summary_uses_the_load_window():
    reports = {"srv0": [(t, json.loads(report(t, t * 10 if 3 <= t <= 8 else 1000)))
                        for t in range(12)]}
    s = au.summarize(reports, {}, {}, window=(3.0, 8.0))
    assert s["per_server"]["srv0"]["busy_cores"] == 10.0


SAR = """Linux 6.1 (srv0)

12:00:01 AM     IFACE   rxpck/s   txpck/s    rxkB/s    txkB/s
12:00:02 AM        lo    900.00    900.00  99999.00  99999.00
12:00:02 AM      eth0   1000.00   1000.00 1250000.00   100.00
12:00:03 AM      eth0   1000.00   1000.00 2500000.00   100.00
12:00:04 AM      eth0   1000.00   1000.00 9000000.00   100.00
Average:         eth0   1000.00   1000.00 9999999.00   100.00
"""


def test_peak_rx_uses_one_interface_inside_the_window():
    assert au.peak_rx_gbps(SAR, "eth0", (2, 3)) == pytest.approx(2500000 * 1024 * 8 / 1e9)
    assert au.peak_rx_gbps(SAR, "eth0", (2, 2)) == pytest.approx(1250000 * 1024 * 8 / 1e9)
    assert au.peak_rx_gbps(SAR, "lo") == pytest.approx(99999 * 1024 * 8 / 1e9)
    assert au.peak_rx_gbps(SAR, "eth0", (50, 60)) is None
    assert au.peak_rx_gbps("", "eth0") is None


def test_summary_needs_two_reports_in_the_window():
    reports = {"srv0": [(t, json.loads(report(t, t))) for t in range(10)]}
    s = au.summarize(reports, {}, {}, window=(4.5, 5.5))
    e = s["per_server"]["srv0"]
    assert "error" in e and "busy_cores" not in e
    s = au.summarize(reports, {}, {}, window=(3, 8))
    assert s["per_server"]["srv0"]["report_span"] == {"first_wall_s": 3, "last_wall_s": 8}


def test_percentiles_are_per_load():
    loads = {"a": json.loads(load_json(["x"], p50_us=1.0, p99_us=2.0)),
             "b": json.loads(load_json(["x"], p50_us=5.0, p99_us=9.0))}
    s = au.summarize({}, loads, {})
    assert s["loads"]["a"]["p99_us"] == 2.0 and s["loads"]["b"]["p99_us"] == 9.0
    assert s["worst_load_p99_us"] == 9.0 and "p99_us" not in s


# ---------- sadf, epoch based ----------

SADF = """# hostname;interval;timestamp;IFACE;rxpck/s;txpck/s;rxkB/s;txkB/s;rxcmp/s;txcmp/s;rxmcst/s;%ifutil
auth0;1;1700000000;ens5;1000.00;900.00;125000.00;62500.00;0.00;0.00;0.00;1.00
auth0;1;1700000000;lo;5.00;5.00;1.00;1.00;0.00;0.00;0.00;0.00
auth0;1;1700000001;ens5;1000.00;900.00;250000.00;12500.00;0.00;0.00;0.00;2.00
auth0;1;1700000001;enp55s0;7.00;7.00;1000.00;2000.00;0.00;0.00;0.00;0.00
"""


def test_parse_sadf_dev_two_nics():
    d = parse_sadf_dev(SADF)
    k = 1024 * 8 / 1e9  # sysstat kB are 1024 bytes
    assert set(d) == {"ens5", "lo", "enp55s0"}
    assert d["ens5"] == [(1700000000.0, pytest.approx(125000 * k), pytest.approx(62500 * k)),
                         (1700000001.0, pytest.approx(250000 * k), pytest.approx(12500 * k))]
    assert d["enp55s0"] == [(1700000001.0, pytest.approx(1000 * k), pytest.approx(2000 * k))]
    assert parse_sadf_dev("") == {} and parse_sadf_dev("# only a header\n") == {}
    assert au.SADF_DEV == "sadf -d -U {path} -- -n DEV"


def test_net_gbps_across_utc_midnight():
    # 2023-11-14 23:59:59 and 2023-11-15 00:00:01 UTC
    t0 = 1700006399.0
    s = [(t0, 1.0, 0.5), (t0 + 1, 3.0, 0.1), (t0 + 2, 2.0, 0.7), (t0 + 3, 99.0, 99.0)]
    r = net_gbps(s, (t0, t0 + 2))
    assert r == {"peak_rx": 3.0, "mean_rx": 2.0, "peak_tx": 0.7,
                 "mean_tx": pytest.approx(0.43333333)}


def test_net_gbps_no_samples():
    assert net_gbps([], (0, 10)) is None
    assert net_gbps([(5.0, 1.0, 1.0)], (6, 10)) is None


@pytest.fixture
def tz(monkeypatch):
    def set_tz(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()
    yield set_tz
    monkeypatch.undo()
    time.tzset()


def load_win(start, end, **kw):
    r = json.loads(load_json(["x"], **kw))
    r.update(window_start_unix=start, window_end_unix=end)
    return r


def test_window_is_tz_independent(tz):
    loads = {"a": load_win(1700000000.0, 1700000030.0), "b": load_win(1700000002.0, 1700000032.0)}
    got = []
    for name in ("UTC", "America/Los_Angeles"):
        tz(name)
        got.append(measurement_window(loads))
    assert got[0] == got[1] == (1700000003.0, 1700000029.0)


def test_window_staggered_and_no_overlap():
    loads = {"a": load_win(100.0, 140.0), "b": load_win(110.0, 150.0), "c": load_win(105.0, 145.0)}
    assert measurement_window(loads) == (111.0, 139.0)
    assert measurement_window(loads, trim_s=0) == (110.0, 140.0)
    assert measurement_window({"a": load_win(100.0, 110.0), "b": load_win(110.0, 120.0)}) is None
    assert measurement_window({"a": load_win(100.0, 101.5)}) is None  # trimmed away
    assert measurement_window({}) is None


@pytest.mark.parametrize("bad", [dict(window_start_unix=0, window_end_unix=0, seconds=0),
                                 dict(), dict(window_start_unix=50.0, window_end_unix=40.0)])
def test_window_ignores_a_load_without_one(bad):
    good = load_win(100.0, 140.0)
    failed = json.loads(load_json(["x"], error="boom"))
    failed.update(bad)
    assert measurement_window({"a": good, "b": failed}) is None
    assert measurement_window({"b": failed}) is None


# ---------- point_failures ----------

def srv_records(t0=1000.0, n=40, stop=True, ready=True, miss=False):
    recs = [{"event": "ready", "unix_s": t0 - 5}] if ready else []
    recs += [{"event": "report", "unix_s": t0 + i, "wall_s": float(i), "cpu_s": 30.0 * i,
              "db_lookups": 1, "threads": 1} for i in range(n)]
    if miss:
        recs.append({"event": "cache_miss", "unix_s": t0 + 5, "wall_s": 5.0, "cpu_s": 1.0,
                     "db_lookups": 1, "threads": 1})
    if stop:
        recs.append({"event": "stop", "unix_s": t0 + n, "wall_s": float(n), "cpu_s": 30.0 * n,
                     "db_lookups": 1, "threads": 1})
    return recs


def good_point():
    servers = {"auth0": srv_records()}
    loads = {"authload0": load_win(1005.0, 1035.0)}
    units = {"auth0": "success", "authload0": "success"}
    t = [1000.0 + i for i in range(1, 40)]
    sar = {r: {"ens5": [(x, 1.0, 1.0) for x in t]} for r in units}
    nics = {r: "ens5" for r in units}
    return servers, loads, units, sar, nics


def fails(s, l, u, sar, nics):
    return " | ".join(point_failures(s, l, u, sar, nics))


def test_point_failures():
    s, l, u, sar, nics = good_point()
    assert point_failures(s, l, u, sar, nics) == []

    s["auth0"] = srv_records(ready=False)
    assert "auth0: no ready" in fails(s, l, u, sar, nics)
    s["auth0"] = srv_records(miss=True)
    assert "auth0: cache_miss" in fails(s, l, u, sar, nics)
    s["auth0"] = srv_records(stop=False)
    assert "auth0: no final stop" in fails(s, l, u, sar, nics)
    s["auth0"] = srv_records()
    u["auth0"] = "failed"
    assert "auth0: unit failed" in fails(s, l, u, sar, nics)
    u["auth0"] = "success"
    l["authload0"]["error"] = "connect refused"
    assert "authload0: connect refused" in fails(s, l, u, sar, nics)
    l["authload0"]["error"] = ""
    l["authload0"]["failed_txs"] = 3
    assert "authload0: 3 failed txs" in fails(s, l, u, sar, nics)
    l["authload0"]["failed_txs"] = 0
    l["authload0"]["abandoned"] = True
    assert "authload0: abandoned" in fails(s, l, u, sar, nics)
    l["authload0"]["abandoned"] = False
    l["authload0"]["txs"] = 0
    assert "authload0: no txs" in fails(s, l, u, sar, nics)
    l["authload0"]["txs"] = 10
    u["authload0"] = "failed"
    assert "authload0: unit failed" in fails(s, l, u, sar, nics)
    u["authload0"] = "success"
    s["auth0"] = srv_records(n=1)
    assert "auth0: fewer than two reports" in fails(s, l, u, sar, nics)
    # no window: a load that failed before it started
    s, l, u, sar, nics = good_point()
    l["authload0"].update(window_start_unix=0, window_end_unix=0, seconds=0, error="bind failed")
    out = point_failures(s, l, u, sar, nics)
    assert "no window" in " ".join(out) and "authload0: bind failed" in out


def test_sar_cannot_be_skipped():
    s, l, u, sar, nics = good_point()
    assert "auth0: no sar" in fails(s, l, u, {}, nics)
    assert "authload0: no sar" in fails(s, l, u, {"auth0": sar["auth0"]}, nics)
    assert "auth0: no sar" in fails(s, l, u, sar, {"authload0": "ens5"})  # NIC unknown
    assert "auth0: no sar" in fails(s, l, u, {**sar, "auth0": {"eth9": [(1010.0, 1.0, 1.0)]}}, nics)
    outside = {**sar, "auth0": {"ens5": [(5000.0, 1.0, 1.0)]}}
    assert "auth0: no sar samples in the window" in fails(s, l, u, outside, nics)


def test_started_unit_without_output_fails():
    s, l, u, sar, nics = good_point()
    u["authload1"] = "failed"  # started, died before writing JSON
    sar["authload1"] = sar["authload0"]
    nics["authload1"] = "ens5"
    out = point_failures(s, l, u, sar, nics)
    assert "authload1: unit failed (failed)" in out and "authload1: no output" in out
    assert not any(m.startswith("authload0") for m in out)
    u["authload1"] = "success"
    assert "authload1: no output" in point_failures(s, l, u, sar, nics)
    u.pop("authload1")
    u["auth1"] = "success"
    sar["auth1"], nics["auth1"] = sar["auth0"], "ens5"
    assert "auth1: no output" in point_failures(s, l, u, sar, nics)
    s["auth1"] = []
    assert "auth1: no output" in point_failures(s, l, u, sar, nics)


def test_server_line_without_unix_s_fails_and_summary_survives():
    s, l, u, sar, nics = good_point()
    del s["auth0"][10]["unix_s"]
    assert "auth0: line without unix_s" in fails(s, l, u, sar, nics)
    summarize_point(s, l, sar, nics, {"auth0": "10.0.0.1:7700"}, measurement_window(l))


# ---------- summarize_point ----------

def point(p50a=100.0, p50b=200.0, tx_gbps=1.0, cpu_s=120.0):
    servers = {"auth0": srv_records(), "auth1": srv_records()}
    for r in servers["auth1"]:
        if "cpu_s" in r:
            r["cpu_s"] = r["cpu_s"] * 2 / 3  # 20 busy cores vs 30
    addrs = {"auth0": "10.0.0.1:7700", "auth1": "10.0.0.2:7700"}
    two = list(addrs.values())
    loads = {"authload0": load_win(1005.0, 1035.0, seconds=30.0, p50_us=p50a, p99_us=900.0, load_cpu_s=cpu_s),
             "authload1": load_win(1006.0, 1036.0, seconds=30.0, p50_us=p50b, p99_us=1500.0, load_cpu_s=cpu_s)}
    for r in loads.values():
        r["per_server"] = [{"server": a, "txs": 1, "txs_per_s": 250000.0} for a in two]
        r["txs_per_s"] = 500000.0
    t = [1000.0 + i for i in range(1, 40)]
    nic = lambda g, tx: [(x, g, tx) for x in t]  # noqa: E731
    sar = {"auth0": {"ens5": nic(10.0, 0.5), "lo": nic(99.0, 99.0)},
           "auth1": {"ens5": nic(12.0, 0.5)},
           "authload0": {"ens5": nic(0.5, tx_gbps)}, "authload1": {"ens5": nic(0.5, 2.0)}}
    nics = {h: "ens5" for h in sar}
    ena = {h: {"bw_in_allowance_exceeded": 0} for h in sar}
    window = measurement_window(loads)
    return servers, loads, sar, nics, addrs, window, ena


def test_summary_keyed_by_role():
    s = summarize_point(*point())
    assert set(s["per_server"]) == {"auth0", "auth1"}
    assert set(s["loads"]) == {"authload0", "authload1"}
    a0 = s["per_server"]["auth0"]
    assert a0["txs_per_s"] == 500000.0
    assert a0["busy_cores"] == pytest.approx(30.0)
    assert a0["us_per_tx"] == pytest.approx(60.0)
    assert a0["peak_rx_gbps"] == 10.0 and a0["mean_rx_gbps"] == 10.0
    assert s["per_server"]["auth1"]["busy_cores"] == pytest.approx(20.0)
    l0 = s["loads"]["authload0"]
    assert l0["cpu_cores"] == pytest.approx(4.0) and l0["p50_us"] == 100.0
    assert l0["peak_tx_gbps"] == 1.0 and l0["mean_tx_gbps"] == 1.0
    assert s["txs_per_s"] == 1_000_000.0
    assert s["busy_cores_mean"] == pytest.approx(25.0)
    assert s["us_per_tx_mean"] == pytest.approx(50.0)
    assert s["peak_rx_gbps_max"] == 12.0
    assert s["load_cpu_cores"] == pytest.approx(8.0)
    assert s["peak_tx_gbps_max"] == 2.0
    assert s["worst_load_p50_us"] == 200.0 and s["worst_load_p99_us"] == 1500.0
    assert s["ena"]["auth0"] == {"bw_in_allowance_exceeded": 0}
    text = json.dumps(s)
    assert "10.0.0" not in text  # never an IP


def test_headroom_needs_evidence():
    servers, loads, sar, nics, addrs, window, ena = point()
    del sar["authload1"]
    r = summarize_point(servers, loads, sar, nics, addrs, window, ena)
    assert r["load_headroom"] == "not shown" and "authload1" in r["load_headroom_reason"]
    servers, loads, sar, nics, addrs, window, ena = point()
    loads["authload0"].pop("seconds")
    r = summarize_point(servers, loads, sar, nics, addrs, window, ena)
    assert r["load_headroom"] == "not shown" and "authload0" in r["load_headroom_reason"]
    assert summarize_point(*point())["load_headroom_reason"] is None
    assert summarize_point({}, {}, {}, {}, {}, None)["load_headroom"] == "not shown"


@pytest.mark.parametrize("how", ["missing", "null"])
def test_missing_load_cpu_gives_no_headroom_not_an_exception(how):
    servers, loads, sar, nics, addrs, window, ena = point()
    if how == "missing":
        del loads["authload1"]["load_cpu_s"]
    else:
        loads["authload1"]["load_cpu_s"] = None
    r = summarize_point(servers, loads, sar, nics, addrs, window, ena)
    assert r["load_headroom"] == "not shown" and "authload1" in r["load_headroom_reason"]
    assert r["loads"]["authload1"]["cpu_cores"] is None and r["load_cpu_cores"] is None


def test_load_headroom_rule():
    assert summarize_point(*point())["load_headroom"] == "shown"
    assert summarize_point(*point(tx_gbps=24.0))["load_headroom"] == "shown"  # not above
    assert summarize_point(*point(tx_gbps=24.1))["load_headroom"] == "not shown"
    # 48 busy cores is the edge: cpu_s 120 / 30 s... use 48 and 48.1 cores of the 30 s window
    assert summarize_point(*point(cpu_s=48.0 * 30))["load_headroom"] == "shown"
    assert summarize_point(*point(cpu_s=48.1 * 30))["load_headroom"] == "not shown"


# ---------- ENA ----------

def test_ena_delta_missing_and_reset():
    before = {"bw_in_allowance_exceeded": 5, "bw_out_allowance_exceeded": 9,
              "pps_allowance_exceeded": 1}
    after = {"bw_in_allowance_exceeded": 8, "bw_out_allowance_exceeded": 2,
             "pps_allowance_exceeded": 1, "conntrack_allowance_exceeded": 4}
    assert ena_delta(before, after) == {
        "bw_in_allowance_exceeded": 3,
        "bw_out_allowance_exceeded": None,  # went down: counter reset
        "pps_allowance_exceeded": 0,
        "conntrack_allowance_exceeded": None}  # missing before
    assert set(ena_delta({}, {})) == set(ena_delta(before, after))
    assert all(v is None for v in ena_delta({}, {}).values())


# ---------- load start skew (aligned load windows) ----------

def test_load_start_skew_fails_the_point_above_the_limit():
    from whitney.auth_summary import LOAD_START_SKEW_LIMIT_S, load_start_skew
    assert LOAD_START_SKEW_LIMIT_S == 0.1
    s, l, u, sar, nics = good_point()
    l["authload1"] = load_win(1005.0 + LOAD_START_SKEW_LIMIT_S, 1035.0)
    u["authload1"], sar["authload1"], nics["authload1"] = "success", sar["authload0"], "ens5"
    assert load_start_skew(l) == pytest.approx(0.1)
    assert not any("skew" in m for m in point_failures(s, l, u, sar, nics))  # not above
    l["authload1"] = load_win(1005.25, 1035.25)
    out = point_failures(s, l, u, sar, nics)
    assert "load start skew 0.250 s is above 0.1 s" in out
    # Loads without a window do not count; one load has no skew.
    assert load_start_skew({"a": load_win(1005.0, 1035.0)}) == 0
    assert load_start_skew({}) is None
    failed = load_win(0, 0)
    assert load_start_skew({"a": load_win(1005.0, 1035.0), "b": failed}) == 0


def test_summary_records_load_start_skew():
    s, l, u, sar, nics = good_point()
    l["authload1"] = load_win(1005.05, 1035.05)
    sar["authload1"], nics["authload1"] = sar["authload0"], "ens5"
    out = summarize_point(s, l, sar, nics, {"auth0": "x"}, measurement_window(l))
    assert out["load_start_skew_s"] == pytest.approx(0.05)
    assert summarize_point({}, {}, {}, {}, {}, None)["load_start_skew_s"] is None
