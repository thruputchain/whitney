"""Auth results: load auth sweeps, pool them per scheme and point, the
summary files, the chart, and the commands that make them."""
import json
import math
import statistics
from dataclasses import replace
from pathlib import Path

import pytest
from make_fixtures import auth_scenario, scenario, write_auth_run, write_run

from whitney.auth_results import (NIC_GBPS, load_auth_runs, summarize_auth, tree_kind,
                                  write_auth_summary)
from whitney.chart import auth_figure
from whitney.cli import main
from whitney.config import AuthPoint
from whitney.results import load_runs

ED = "20261218-1000-auth-ec2-ed25519-v0.1.31-sweep"
ML = "20261218-1100-auth-ec2-mldsa65-v0.1.31-sweep"
ML_RERUN = "20261218-1300-auth-ec2-mldsa65-v0.1.31-sweep"  # rep 2 again, repetitions = 1
POINTS = [AuthPoint(*p) for p in
          ([1, 8, 2], [1, 16, 2], [1, 32, 2], [1, 64, 2], [1, 64, 4], [2, 64, 4])]
RX_BYTES = {"ed25519": 400.0, "mldsa65": 3660.0}
NOT_READY = "auth0: server not ready after 600 s (unit active, no ready line)"


def tps(scheme: str, p: AuthPoint, rep: int, sweep: str = "") -> float:
    """The synthetic tx/s of a point: Ed25519 scales with K; ML-DSA stops at
    1M per server. Reps differ by 1%; M = 2 is 1% below M = 4; the rerun is
    2% above."""
    per_server = 50_000.0 * p.k if scheme == "ed25519" else min(40_000.0 * p.k, 1e6)
    v = per_server * p.n * (1 + 0.01 * (rep - 2))
    if p.m == 2:
        v *= 0.99
    return v * (1.02 if sweep == ML_RERUN else 1.0)


def run_name(sweep: str, p: AuthPoint, rep: int) -> str:
    stamp, scheme = sweep[:13], "ed25519" if "ed25519" in sweep else "mldsa65"
    return f"{stamp}-auth-ec2-{scheme}-v0.1.31-n{p.n}-c{p.k}-m{p.m}-r{rep}"


def make_sweep(root: Path, sweep: str, reps=(1, 2, 3), repetitions=3, failed=(), over=None):
    """failed: (rep, point) pairs that are recorded failed (no summary).
    over: (rep, point) -> write_auth_run arguments (scenario: its scenario)."""
    over = over or {}
    scheme = "ed25519" if "ed25519" in sweep else "mldsa65"
    s = auth_scenario(root, name=f"auth-ec2-{scheme}", signature_scheme=scheme,
                      repetitions=repetitions)
    for rep in reps:
        for p in POINTS:
            name = run_name(sweep, p, rep)
            if (rep, p) in failed:
                write_auth_run(root / sweep, name, s, status="failed", error=NOT_READY
                               + "\nauth0 stderr: warming 16384 accounts")
                continue
            kw = {"tps": tps(scheme, p, rep, sweep), "rx_bytes": RX_BYTES[scheme],
                  **over.get((rep, p), {})}
            write_auth_run(root / sweep, name, kw.pop("scenario", s), **kw)
    (root / sweep / "sweep.json").write_text(json.dumps(
        {"seed": 1, "order": [[list(p) for p in POINTS]] * len(reps), "scenario": s.name,
         "aborted": False, "abort_reason": None, "cleanup": [], "runs": []}, indent=2) + "\n")
    return root / sweep


@pytest.fixture(scope="module")
def sweeps(tmp_path_factory):
    """Ed25519: 3 reps, all ok. ML-DSA: 3 reps, [1, 8, 2] failed in rep 2,
    and rep 2 rerun as a sweep of its own."""
    root = tmp_path_factory.mktemp("auth")
    make_sweep(root, ED)
    make_sweep(root, ML, failed={(2, POINTS[0])})
    make_sweep(root, ML_RERUN, reps=(1,), repetitions=1)
    return root


def row(rows, scheme, *point):
    (r,) = [r for r in rows if r.scheme == scheme and (r.n, r.k, r.m) == point]
    return r


# ---- loading and pooling ---------------------------------------------------------------


def test_headline_and_band_are_over_reps(sweeps):
    rows = summarize_auth(load_auth_runs([sweeps / ED]))
    assert [(r.n, r.k, r.m) for r in rows] == sorted(tuple(p) for p in POINTS)
    r = row(rows, "ed25519", 1, 64, 2)
    want = [tps("ed25519", POINTS[3], rep) for rep in (1, 2, 3)]
    assert (r.ok, r.failed) == (3, 0)
    assert (r.median_tps, r.min_tps, r.max_tps) == pytest.approx((want[1], want[0], want[2]))
    assert r.per_rep == [("r1", pytest.approx(want[0])), ("r2", pytest.approx(want[1])),
                         ("r3", pytest.approx(want[2]))]
    assert r.busy_cores == pytest.approx(want[1] * 30 / 1e6)
    assert r.us_per_tx == pytest.approx(30.0)
    assert r.rx_bytes_per_tx == pytest.approx(400.0, rel=1e-3)
    assert r.server_rx_gbps == pytest.approx(want[1] * 400 * 8 / 1e9, rel=1e-3)
    assert r.load_tx_gbps == pytest.approx(want[1] / 2 * 400 * 8 / 1e9, rel=1e-3)
    assert r.load_cpu_cores == pytest.approx(20.0)
    assert (r.p50_us, r.p99_us) == (300.0, 900.0)
    # Two ENA counters went up per host: 1 + 2 hosts, 1 pps each; bw out by 0.
    assert r.ena == {"bw_in_allowance_exceeded": 0, "bw_out_allowance_exceeded": 0,
                     "pps_allowance_exceeded": 3, "conntrack_allowance_exceeded": 0}
    assert r.headroom == "shown" and r.headroom_reasons == []


def test_failed_runs_are_listed_and_left_out_of_the_headline(sweeps, tmp_path):
    rows = summarize_auth(load_auth_runs([sweeps / ML]))
    r = row(rows, "mldsa65", 1, 8, 2)
    r1, r3 = tps("mldsa65", POINTS[0], 1), tps("mldsa65", POINTS[0], 3)
    assert (r.ok, r.failed) == (2, 1)
    assert r.median_tps == pytest.approx(statistics.median([r1, r3]))
    assert (r.min_tps, r.max_tps) == pytest.approx((r1, r3))
    assert r.per_rep == [("r1", pytest.approx(r1)), ("r3", pytest.approx(r3))]
    assert r.failed_runs == [(run_name(ML, POINTS[0], 2), NOT_READY)]
    write_auth_summary(rows, tmp_path / "auth-summary")
    md = (tmp_path / "auth-summary.md").read_text()
    assert f"Failed runs (not used):\n\n- {run_name(ML, POINTS[0], 2)}: {NOT_READY}\n" in md
    assert "| mldsa65 | 1 | 8 | 2 | 2 | 1 |" in md


def test_a_rerun_rep_replaces_the_excluded_one(sweeps):
    runs = load_auth_runs([sweeps / ML, sweeps / ML_RERUN], exclude={(ML, 2)})
    assert {(r.sweep, r.rep) for r in runs} == {(ML, 1), (ML, 3), (ML_RERUN, 1)}
    rows = summarize_auth(runs)
    r = row(rows, "mldsa65", 1, 8, 2)
    assert (r.ok, r.failed, r.failed_runs) == (3, 0, [])
    rerun = tps("mldsa65", POINTS[0], 1, ML_RERUN)
    assert r.per_rep == [("20261218-1100-r1", pytest.approx(tps("mldsa65", POINTS[0], 1))),
                         ("20261218-1100-r3", pytest.approx(tps("mldsa65", POINTS[0], 3))),
                         ("20261218-1300-r1", pytest.approx(rerun))]


def test_more_ok_runs_than_repetitions_is_an_error(sweeps):
    # Without --exclude, every point that was ok in rep 2 now has 4 ok runs.
    with pytest.raises(ValueError, match=r"mldsa65 \[1, 16, 2\]: 4 ok runs, more than "
                                         r"repetitions \(3\)") as e:
        summarize_auth(load_auth_runs([sweeps / ML, sweeps / ML_RERUN]))
    assert run_name(ML_RERUN, POINTS[1], 1) in str(e.value)
    assert run_name(ML, POINTS[1], 2) in str(e.value)
    assert "--exclude" in str(e.value)


def test_the_rerun_limit_is_the_original_repetitions(tmp_path):
    """Every original rep excluded and each rerun as a sweep of its own
    (repetitions = 1): the limit is still the original 3."""
    make_sweep(tmp_path, ML, failed={(rep, POINTS[0]) for rep in (1, 2, 3)})
    reruns = [f"20261218-13{i}0-auth-ec2-mldsa65-v0.1.31-sweep" for i in range(4)]
    for sweep in reruns:
        make_sweep(tmp_path, sweep, reps=(1,), repetitions=1)
    exclude = {(ML, rep) for rep in (1, 2, 3)}
    runs = load_auth_runs([tmp_path / ML, *(tmp_path / s for s in reruns[:3])], exclude=exclude)
    assert row(summarize_auth(runs), "mldsa65", 1, 8, 2).ok == 3
    runs = load_auth_runs([tmp_path / ML, *(tmp_path / s for s in reruns)], exclude=exclude)
    with pytest.raises(ValueError, match=r"mldsa65 \[1, 8, 2\]: 4 ok runs, more than "
                                         r"repetitions \(3\)"):
        summarize_auth(runs)


def test_exclude_must_name_a_rep_that_is_there(sweeps):
    with pytest.raises(ValueError, match=f"--exclude {ML}:7 matches no run"):
        load_auth_runs([sweeps / ML], exclude={(ML, 7)})


@pytest.mark.parametrize("field,value", [
    ("auth_batch", 32), ("auth_pattern", "fixed"), ("auth_accounts", 1000),
    ("auth_connections", 32), ("auth_in_flight", 2048), ("auth_seconds", 60),
    ("auth_warmup", 10), ("archive_sha256", "b" * 64)])
def test_a_mismatched_setting_is_an_error(tmp_path, field, value):
    s = auth_scenario(tmp_path, name="auth-ec2-ed25519", signature_scheme="ed25519",
                      repetitions=3)
    odd = run_name(ED, POINTS[2], 3)
    over = ({"sha": value} if field == "archive_sha256"
            else {"scenario": replace(s, **{field: value})})
    make_sweep(tmp_path, ED, over={(3, POINTS[2]): over})
    with pytest.raises(ValueError, match=f"ed25519: ok runs differ in {field}") as e:
        summarize_auth(load_auth_runs([tmp_path / ED]))
    assert odd in str(e.value)


def test_schemes_may_differ_in_settings_between_them(sweeps, tmp_path):
    rows = summarize_auth(load_auth_runs([sweeps / ED, sweeps / ML]))
    assert {r.scheme for r in rows} == {"ed25519", "mldsa65"}
    assert len(rows) == 12


def test_run_dirs_must_be_auth(tmp_path):
    write_run(tmp_path / "x", "20261021-1000-x-v1-n1-r1", scenario(tmp_path), tps=1)
    with pytest.raises(ValueError, match="not an auth run"):
        load_auth_runs([tmp_path / "x"])


def test_ok_run_without_summary_is_invalid(tmp_path):
    s = auth_scenario(tmp_path, repetitions=3)
    d = write_auth_run(tmp_path / "sw", run_name(ML, POINTS[0], 1), s)
    (d / "summary.json").unlink()
    (r,) = load_auth_runs([tmp_path / "sw"])
    assert (r.status, r.error) == ("invalid", "no summary.json")
    (rw,) = summarize_auth([r])
    assert (rw.ok, rw.failed) == (0, 1)
    assert rw.failed_runs == [(d.name, "invalid: no summary.json")]
    assert math.isnan(rw.median_tps) and rw.headroom == "not shown"


def test_tree_kind(sweeps, tmp_path):
    assert tree_kind(sweeps / ED) == "auth"
    write_run(tmp_path / "x", "20261021-1000-x-v1-n1-r1", scenario(tmp_path), tps=1)
    assert tree_kind(tmp_path / "x") == "exec"
    write_auth_run(tmp_path / "x", run_name(ML, POINTS[0], 1), auth_scenario(tmp_path))
    with pytest.raises(ValueError, match="both exec and auth runs"):
        tree_kind(tmp_path / "x")


def test_tree_kind_of_a_sweep_without_run_dirs(tmp_path):
    """No run dir yet: the kind comes from the sweep's scenario."""
    auth = tmp_path / "a"
    auth.mkdir()
    (auth / "sweep.json").write_text(json.dumps(
        {"scenario": "auth-ec2-ed25519", "order": [[[1, 8, 2], [1, 64, 4]]], "runs": []}))
    assert tree_kind(auth) == "auth"
    # A scenario no checkout ships: the shape of its points says it.
    (auth / "sweep.json").write_text(json.dumps(
        {"scenario": "my-auth", "order": [[[1, 8, 2]]], "runs": []}))
    assert tree_kind(auth) == "auth"
    exec_ = tmp_path / "e"
    exec_.mkdir()
    (exec_ / "sweep.json").write_text(json.dumps(
        {"scenario": "exec-scaling-l3", "order": [[2, 1]], "runs": []}))
    assert tree_kind(exec_) == "exec"
    # A run dir without status.json (cut off at the start) has its scenario.
    d = tmp_path / "c" / run_name(ML, POINTS[0], 1)
    d.mkdir(parents=True)
    (d / "scenario.resolved.toml").write_text(auth_scenario(tmp_path).to_toml())
    assert tree_kind(tmp_path / "c") == "auth"


def test_two_sweep_dirs_with_one_name_are_an_error(tmp_path):
    """Separate clusters with one sweep dir name could pass as one cluster
    (a false M pair, a wrong --exclude): refused."""
    (tmp_path / "a").mkdir()
    make_sweep(tmp_path / "a", ED)
    (tmp_path / "b").mkdir()
    make_sweep(tmp_path / "b", ED, reps=(1,), repetitions=1)
    with pytest.raises(ValueError, match=f"two sweep dirs named {ED}"):
        load_auth_runs([tmp_path / "a" / ED, tmp_path / "b" / ED])


def test_a_truncated_status_json_is_a_failed_run(tmp_path):
    make_sweep(tmp_path, ED)
    d = tmp_path / ED / run_name(ED, POINTS[2], 2)
    (d / "status.json").write_text('{"status": "ok", "err')
    runs = load_auth_runs([tmp_path / ED])
    assert len(runs) == 3 * len(POINTS)
    (r,) = [r for r in runs if r.dir == d]
    assert (r.status, r.error) == ("failed", "unreadable status.json")
    rw = row(summarize_auth(runs), "ed25519", 1, 32, 2)
    assert (rw.ok, rw.failed, rw.failed_runs) == (2, 1, [(d.name, "unreadable status.json")])


def test_exec_load_runs_refuses_auth_run_dirs(sweeps):
    with pytest.raises(ValueError, match="auth run"):
        load_runs(sweeps / ED)


# ---- load headroom -------------------------------------------------------------------


def test_load_headroom_per_point_rule(tmp_path):
    over = {(2, POINTS[3]): {"load_cores": 50.0}}  # one load host above 48 cores
    make_sweep(tmp_path, ED, over=over)
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    r = row(rows, "ed25519", 1, 64, 2)
    assert r.headroom == "not shown"
    assert r.headroom_reasons == ["r2: a load host is over the limit"]
    assert row(rows, "ed25519", 1, 32, 2).headroom == "shown"


def test_load_headroom_missing_evidence(tmp_path):
    make_sweep(tmp_path, ED)
    f = tmp_path / ED / run_name(ED, POINTS[1], 1) / "summary.json"
    doc = json.loads(f.read_text())
    doc.update(load_headroom="not shown", load_headroom_reason="authload1: no tx Gbps")
    f.write_text(json.dumps(doc))
    r = row(summarize_auth(load_auth_runs([tmp_path / ED])), "ed25519", 1, 16, 2)
    assert (r.headroom, r.headroom_reasons) == ("not shown", ["r1: authload1: no tx Gbps"])


def test_paired_m_comparison(sweeps, tmp_path):
    rows = summarize_auth(load_auth_runs([sweeps / ED]))
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert r.headroom == "shown"
        assert r.m_check == ["M=4 vs M=2, paired reps (limit +5%): "
                             "r1 +1.01%, r2 +1.01%, r3 +1.01%"]
    assert row(rows, "ed25519", 1, 16, 2).m_check == []
    # M = 4 6% above M = 2 in rep 2: both points lose their headroom.
    p2 = AuthPoint(1, 64, 2)
    make_sweep(tmp_path, ED, over={(2, p2): {"tps": tps("ed25519", p2, 2) / 0.99 / 1.06}})
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert r.headroom == "not shown"
        assert r.headroom_reasons == ["M=4 is +6.00% above M=2 in r2 (limit +5%)"]


def test_paired_m_comparison_needs_a_pair(sweeps):
    rows = summarize_auth(load_auth_runs([sweeps / ED], exclude={(ED, 1), (ED, 3)}))
    assert row(rows, "ed25519", 1, 64, 2).headroom == "shown"
    # M = 4 only in rep 1, M = 2 only in reps 2 and 3: no pair.
    runs = [r for r in load_auth_runs([sweeps / ED])
            if not (r.point == AuthPoint(1, 64, 2) and r.rep == 1)
            and not (r.point == AuthPoint(1, 64, 4) and r.rep != 1)]
    rows = summarize_auth(runs)
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert r.headroom == "not shown"
        assert r.headroom_reasons == ["no paired reps of M=4 and M=2"]
        assert r.m_check == ["M=4 vs M=2: no paired reps; unpaired: r1 (no M=2), "
                             "r2 (no M=4), r3 (no M=4)"]


def test_an_unpaired_rep_hides_the_headroom(tmp_path):
    """[1, 64, 4] failed in rep 2: reps 1 and 3 pair, rep 2 does not."""
    make_sweep(tmp_path, ED, failed={(2, AuthPoint(1, 64, 4))})
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert r.headroom == "not shown"
        assert r.headroom_reasons == ["unpaired reps of M=4 and M=2: r2"]
        assert r.m_check == ["M=4 vs M=2, paired reps (limit +5%): r1 +1.01%, r3 +1.01%; "
                             "unpaired: r2 (no M=4)"]


def test_the_m_pair_is_required(sweeps):
    """No [1, 64, 2] run at all: [1, 64, 4] has no pair, so no headroom."""
    runs = [r for r in load_auth_runs([sweeps / ED]) if r.point != AuthPoint(1, 64, 2)]
    r = row(summarize_auth(runs), "ed25519", 1, 64, 4)
    assert r.headroom == "not shown"
    assert r.headroom_reasons == ["no paired reps of M=4 and M=2"]
    assert r.m_check == ["M=4 vs M=2: no paired reps; unpaired: r1 (no M=2), r2 (no M=2), "
                         "r3 (no M=2)"]


def test_an_extra_m_does_not_bypass_the_m_pair(tmp_path):
    """A [1, 64, 8] point: M = 4 is still checked against M = 2."""
    s = auth_scenario(tmp_path, name="auth-ec2-ed25519", signature_scheme="ed25519",
                      repetitions=3, auth_points=[*([list(p) for p in POINTS]), [1, 64, 8]])
    p2, p4, p8 = AuthPoint(1, 64, 2), AuthPoint(1, 64, 4), AuthPoint(1, 64, 8)
    make_sweep(tmp_path, ED, over={(rep, p): {"scenario": s} for rep in (1, 2, 3)
                                   for p in POINTS} | {
        (2, p2): {"scenario": s, "tps": tps("ed25519", p4, 2) / 1.06}})
    for rep in (1, 2, 3):
        write_auth_run(tmp_path / ED, run_name(ED, p8, rep), s, tps=tps("ed25519", p8, rep),
                       rx_bytes=RX_BYTES["ed25519"])
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert r.headroom == "not shown"
        assert "M=4 is +6.00% above M=2 in r2 (limit +5%)" in r.headroom_reasons
    checks = row(rows, "ed25519", 1, 64, 4).m_check
    assert any(c.startswith("M=4 vs M=2, paired reps") for c in checks)


def test_exactly_5_percent_more_passes_the_m_check(tmp_path):
    p2, p4 = AuthPoint(1, 64, 2), AuthPoint(1, 64, 4)
    make_sweep(tmp_path, ED, over={(2, p2): {"tps": 1_000_000.0}, (2, p4): {"tps": 1_050_000.0}})
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    for m in (2, 4):
        r = row(rows, "ed25519", 1, 64, m)
        assert (r.headroom, r.headroom_reasons) == ("shown", [])
        assert "r2 +5.00%" in r.m_check[0]
    (tmp_path / "x").mkdir()
    make_sweep(tmp_path / "x", ED, over={(2, p2): {"tps": 1_000_000.0},
                                         (2, p4): {"tps": 1_050_008.0}})
    r = row(summarize_auth(load_auth_runs([tmp_path / "x" / ED])), "ed25519", 1, 64, 4)
    assert r.headroom_reasons == ["M=4 is +5.00% above M=2 in r2 (limit +5%)"]


# ---- summary files -------------------------------------------------------------------


def test_write_auth_summary(sweeps, tmp_path):
    rows = summarize_auth(load_auth_runs([sweeps / ED, sweeps / ML]))
    write_auth_summary(rows, tmp_path / "auth-summary")
    csv = (tmp_path / "auth-summary.csv").read_text().splitlines()
    assert csv[0] == ("scheme,n,k,m,ok_runs,failed_runs,median_tps,min_tps,max_tps,"
                      "per_rep_tps,busy_cores,us_per_tx,server_rx_gbps,rx_bytes_per_tx,"
                      "load_tx_gbps,load_cpu_cores,worst_p50_us,worst_p99_us,ena_bw_in,"
                      "ena_bw_out,ena_pps,ena_conntrack,load_headroom")
    assert csv[4].startswith("ed25519,1,64,2,3,0,3168000.0,3136320.0,3199680.0,"
                             "r1=3136320.0;r2=3168000.0;r3=3199680.0,95.04,30.0,")
    md = (tmp_path / "auth-summary.md").read_text()
    assert "Load host comparison" in md and "M=4 vs M=2" in md


# ---- chart ---------------------------------------------------------------------------


def _artists(ax, gid):
    return [a for a in [*ax.lines, *ax.collections] if a.get_gid() == gid]


def test_chart_plots_both_schemes(sweeps):
    rows = summarize_auth(load_auth_runs([sweeps / ED, sweeps / ML]))
    fig = auth_figure(rows)
    left, right = fig.axes
    # Left: tx/s vs K at N = 1, M = 2. Right: tx/s vs N at K = 64, M = 4.
    for scheme in ("ed25519", "mldsa65"):
        (line,) = _artists(left, f"{scheme}-median")
        ks = [8, 16, 32, 64]
        assert list(line.get_xdata()) == ks
        assert list(line.get_ydata()) == [row(rows, scheme, 1, k, 2).median_tps for k in ks]
        (line,) = _artists(right, f"{scheme}-median")
        assert list(line.get_xdata()) == [1, 2]  # the [1, 64, 2] point (M = 2) is not in the N panel (M = 4)
        assert list(line.get_ydata()) == [row(rows, scheme, n, 64, 4).median_tps
                                          for n in (1, 2)]
        (band,) = _artists(right, f"{scheme}-band")
        ys = band.get_paths()[0].vertices[:, 1]
        assert min(ys) == row(rows, scheme, 1, 64, 4).min_tps
        assert max(ys) == row(rows, scheme, 2, 64, 4).max_tps
        # Dashed network cap: 30 Gbps x N / (mean server rx bytes per tx).
        b = statistics.mean(r.rx_bytes_per_tx for r in rows if r.scheme == scheme)
        (cap,) = _artists(right, f"{scheme}-cap")
        assert cap.get_linestyle() == "--"
        assert list(cap.get_xdata()) == [1, 2]
        assert list(cap.get_ydata()) == pytest.approx([NIC_GBPS * 1e9 / 8 * n / b
                                                       for n in (1, 2)])
        (cap,) = _artists(left, f"{scheme}-cap")
        assert list(cap.get_ydata()) == pytest.approx([NIC_GBPS * 1e9 / 8 / b] * 4)
    # The y-axis fits the data and the ML-DSA cap. Ed25519's cap (9.4M per
    # host) is far above its data: still drawn, off the axis, and named in a note.
    ed_b = statistics.mean(r.rx_bytes_per_tx for r in rows if r.scheme == "ed25519")
    for ax in (left, right):
        top = ax.get_ylim()[1]
        (ml_cap,) = _artists(ax, "mldsa65-cap")
        (ed_cap,) = _artists(ax, "ed25519-cap")
        assert max(ml_cap.get_ydata()) < top < max(ed_cap.get_ydata())
        assert ml_cap.get_visible() and ed_cap.get_visible()
        texts = {t.get_gid(): t for t in ax.texts if t.get_gid()}
        note = texts["ed25519-cap-note"]
        assert note.get_visible()
        assert note.get_text() == (f"Ed25519 network cap ≈ {NIC_GBPS * 1e9 / 8 / ed_b:,.0f} "
                                   "tx/s per auth host, off scale")
        assert "mldsa65-cap-note" not in texts
        assert "30 Gbps network cap per auth host" in [t.get_text() for t in ax.texts]
    # ML-DSA [1, 8, 2] has one failed run: marked at the baseline at K = 8.
    (mark,) = _artists(left, "mldsa65-failed")
    assert mark.get_xydata().tolist() == [[8, 0]]
    assert _artists(left, "ed25519-failed") == []
    texts = [t.get_text() for t in left.texts]
    assert "ML-DSA-65: 1 failed" in texts and "Ed25519" in texts


def test_chart_breaks_the_line_at_a_point_with_no_ok_run(tmp_path):
    make_sweep(tmp_path, ED, failed={(rep, POINTS[1]) for rep in (1, 2, 3)})
    rows = summarize_auth(load_auth_runs([tmp_path / ED]))
    (left, _) = auth_figure(rows).axes
    segs = [list(a.get_xdata()) for a in _artists(left, "ed25519-median")]
    assert segs == [[8], [32, 64]]
    (mark,) = _artists(left, "ed25519-failed")
    assert mark.get_xydata().tolist() == [[16, 0]]


def test_failed_labels_of_two_schemes_at_one_point_do_not_overlap(tmp_path):
    make_sweep(tmp_path, ED, failed={(2, POINTS[0])})
    make_sweep(tmp_path, ML, failed={(2, POINTS[0])})
    rows = summarize_auth(load_auth_runs([tmp_path / ED, tmp_path / ML]))
    (left, _) = auth_figure(rows).axes
    labels = [t for t in left.texts if t.get_text().endswith(" failed")]
    assert sorted(t.get_text() for t in labels) == ["Ed25519: 1 failed", "ML-DSA-65: 1 failed"]
    assert [t.xy for t in labels] == [(8, 0), (8, 0)]
    offsets = [t.xyann for t in labels]
    assert len(set(offsets)) == 2 and abs(offsets[0][1] - offsets[1][1]) >= 10


def test_an_extra_m_in_one_scheme_does_not_blank_it_on_the_chart(tmp_path):
    """ML-DSA also ran [1, 64, 8]: each scheme's panels keep their own M
    (the M with the most points), so both schemes and both caps are drawn at
    their own M (2 in the K panel, 4 in the N panel)."""
    make_sweep(tmp_path, ED)
    s = auth_scenario(tmp_path, name="auth-ec2-mldsa65", signature_scheme="mldsa65",
                      repetitions=3, auth_points=[*([list(p) for p in POINTS]), [1, 64, 8]])
    make_sweep(tmp_path, ML, over={(rep, p): {"scenario": s} for rep in (1, 2, 3)
                                   for p in POINTS})
    p8 = AuthPoint(1, 64, 8)
    for rep in (1, 2, 3):
        write_auth_run(tmp_path / ML, run_name(ML, p8, rep), s, tps=tps("mldsa65", p8, rep),
                       rx_bytes=RX_BYTES["mldsa65"])
    rows = summarize_auth(load_auth_runs([tmp_path / ED, tmp_path / ML]))
    left, right = auth_figure(rows).axes
    for scheme in ("ed25519", "mldsa65"):
        (line,) = _artists(left, f"{scheme}-median")
        assert list(line.get_xdata()) == [8, 16, 32, 64]
        assert list(line.get_ydata()) == [row(rows, scheme, 1, k, 2).median_tps
                                          for k in (8, 16, 32, 64)]
        (line,) = _artists(right, f"{scheme}-median")
        assert list(line.get_xdata()) == [1, 2]
        assert list(line.get_ydata()) == [row(rows, scheme, n, 64, 4).median_tps
                                          for n in (1, 2)]
        for ax in (left, right):
            assert len(_artists(ax, f"{scheme}-cap")) == 1
    assert "2 load hosts" in left.get_xlabel() and "4 load hosts" in right.get_xlabel()


def test_chart_needs_points(tmp_path):
    with pytest.raises(ValueError, match="no points"):
        auth_figure([])


# ---- commands ------------------------------------------------------------------------


def test_cli_auth_report(sweeps, tmp_path, capsys):
    out = tmp_path / "report"
    assert main(["auth-report", str(sweeps / ML), str(sweeps / ML_RERUN), str(sweeps / ED),
                 "--out", str(out), "--exclude", f"{sweeps / ML}:2"]) == 0
    assert sorted(p.name for p in out.iterdir()) == [
        "auth-scaling.png", "auth-scaling.svg", "auth-summary.csv", "auth-summary.md"]
    md = (out / "auth-summary.md").read_text()
    assert capsys.readouterr().out == md
    assert "| mldsa65 | 1 | 8 | 2 | 3 | 0 |" in md and "| ed25519 | 1 | 8 | 2 | 3 | 0 |" in md
    svg = (out / "auth-scaling.svg").read_text()
    assert "ML-DSA-65" in svg and "Ed25519" in svg
    # Without the exclusion the rerun rep is one rep too many.
    assert main(["auth-report", str(sweeps / ML), str(sweeps / ML_RERUN),
                 "--out", str(out)]) == 2
    assert "more than repetitions" in capsys.readouterr().err
    for bad in ("nonsense", f"{ML}:0", ":2"):
        with pytest.raises(SystemExit):
            main(["auth-report", str(sweeps / ML), "--out", str(out), "--exclude", bad])
    assert main(["auth-report", str(sweeps / ML), "--out", str(out),
                 "--exclude", f"{ML}:9"]) == 2
    assert "matches no run" in capsys.readouterr().err


def test_cli_summarize_and_chart_auth_sweep(sweeps, tmp_path, capsys):
    import shutil
    root = tmp_path / ED
    shutil.copytree(sweeps / ED, root)
    assert main(["summarize", str(root)]) == 0
    assert capsys.readouterr().out == (root / "auth-summary.md").read_text()
    assert main(["chart", str(root)]) == 0
    assert (root / "auth-scaling.png").stat().st_size > 0
    assert main(["summarize", str(root), "--batch-size", "5"]) == 2
    assert "auth results have no batch size" in capsys.readouterr().err


def test_cli_exec_summarize_still_needs_batch_size(tmp_path, capsys):
    write_run(tmp_path / "x", "20261021-1000-x-v1-n1-r1", scenario(tmp_path), tps=1)
    assert main(["summarize", str(tmp_path / "x")]) == 2
    assert "--batch-size" in capsys.readouterr().err
    assert main(["summarize", str(tmp_path / "x"), "--batch-size", "1"]) == 0


# ---- final review E and M4: runs sweep.json has that left no status.json ----------


def _record_runs(sweep: Path, extra: list[tuple[AuthPoint, int, str]] = ()) -> None:
    """sweep.json's runs as the sweep writes them: every run dir, plus extra
    (point, rep, status) entries."""
    doc = json.loads((sweep / "sweep.json").read_text())
    entries = []
    for d in sorted(p for p in sweep.iterdir() if p.is_dir()):
        n, k, m, rep = (int(x) for x in d.name.rsplit("-n", 1)[1].replace("c", "").replace(
            "m", "").replace("r", "").split("-"))
        entries.append({"run_dir": d.name, "n": n, "cores": k, "m": m, "rep": rep,
                        "status": "ok"})
    for p, rep, st in extra:
        entries.append({"run_dir": run_name(sweep.name, p, rep), "n": p.n, "cores": p.k,
                        "m": p.m, "rep": rep, "status": st})
    doc["runs"] = entries
    (sweep / "sweep.json").write_text(json.dumps(doc, indent=2) + "\n")


def test_a_run_in_sweep_json_without_status_json_is_a_failed_run(tmp_path):
    """Codex I4: an interrupt between sweep.json's entry and the run's inputs
    leaves no status.json (or no run dir): still a failed run, listed."""
    make_sweep(tmp_path, ED, reps=(1, 2))
    sweep = tmp_path / ED
    gone = sweep / run_name(ED, POINTS[1], 2)
    import shutil
    shutil.rmtree(gone)  # no run dir at all
    cut = sweep / run_name(ED, POINTS[2], 2)
    for f in cut.iterdir():  # the run dir, empty
        shutil.rmtree(f) if f.is_dir() else f.unlink()
    _record_runs(sweep, [(POINTS[1], 2, "failed")])
    runs = load_auth_runs([sweep])
    assert len(runs) == 2 * len(POINTS)
    by = {r.dir.name: r for r in runs}
    assert (by[gone.name].status, by[gone.name].error) == ("failed", "no run dir")
    assert (by[cut.name].status, by[cut.name].error) == ("failed", "no status.json")
    assert by[gone.name].point == POINTS[1] and by[gone.name].rep == 2
    rw = row(summarize_auth(runs), "ed25519", *POINTS[1])
    assert (rw.ok, rw.failed, rw.failed_runs) == (1, 1, [(gone.name, "no run dir")])
    assert tree_kind(sweep) == "auth"


def test_a_run_without_its_scenario_is_a_failed_run(tmp_path):
    """Opus M4: status.json without scenario.resolved.toml (an interrupt or a
    full disk while the inputs were written) is one failed run, not an exec
    run that stops the report."""
    make_sweep(tmp_path, ED, reps=(1,))
    sweep = tmp_path / ED
    d = sweep / run_name(ED, POINTS[0], 1)
    (d / "scenario.resolved.toml").unlink()
    _record_runs(sweep)
    assert tree_kind(sweep) == "auth"
    runs = load_auth_runs([sweep])
    (r,) = [r for r in runs if r.dir == d]
    assert (r.status, r.error) == ("failed", "no scenario.resolved.toml")
    assert row(summarize_auth(runs), "ed25519", *POINTS[0]).failed == 1


def test_a_sweep_json_entry_must_name_a_run_dir(tmp_path):
    make_sweep(tmp_path, ED, reps=(1,))
    sweep = tmp_path / ED
    _record_runs(sweep)
    doc = json.loads((sweep / "sweep.json").read_text())
    doc["runs"].append({"run_dir": "../elsewhere-n1-c8-m8-r1", "n": 1, "cores": 8, "m": 8,
                        "rep": 1, "status": "failed"})
    (sweep / "sweep.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="sweep.json"):
        load_auth_runs([sweep])


def test_a_run_with_its_scenario_but_no_status_json_is_placed_by_it(tmp_path):
    """Residual I4: no run of the sweep has a status.json (an interrupt in a
    one-point sweep): each is placed by its own scenario.resolved.toml."""
    make_sweep(tmp_path, ED, reps=(1,))
    sweep = tmp_path / ED
    _record_runs(sweep)
    for d in (p for p in sweep.iterdir() if p.is_dir()):
        (d / "status.json").unlink()
    runs = load_auth_runs([sweep])
    assert len(runs) == len(POINTS)
    assert {(r.status, r.error) for r in runs} == {("failed", "no status.json")}
    assert {r.scheme for r in runs} == {"ed25519"}



def test_failed_runs_are_placed_by_any_surviving_scenario(tmp_path):
    """Residual 2, M2: no status.json anywhere, one scenario gone: the others
    place it."""
    make_sweep(tmp_path, ED, reps=(1,))
    sweep = tmp_path / ED
    _record_runs(sweep)
    dirs = sorted(p for p in sweep.iterdir() if p.is_dir())
    for d in dirs:
        (d / "status.json").unlink()
    (dirs[0] / "scenario.resolved.toml").unlink()
    runs = load_auth_runs([sweep])
    assert len(runs) == len(POINTS) and {r.status for r in runs} == {"failed"}


def test_the_panel_m_on_a_tie_is_the_largest_tied_m():
    from types import SimpleNamespace as R

    from whitney.chart import _panel_m
    rows = [R(scheme="ed25519", m=m) for m in (2, 4, 8, 8, 2, 4)]  # 2, 4 and 8 all twice
    assert _panel_m(rows, "ed25519", lambda r: True) == 8
    assert _panel_m(rows, "ed25519", lambda r: r.m != 8) == 4
    assert _panel_m(rows + [R(scheme="ed25519", m=2)], "ed25519", lambda r: True) == 2
    tied = [R(scheme="ed25519", m=m) for m in (8, 16)]
    assert _panel_m(tied, "ed25519", lambda r: True) == 16
    assert _panel_m(rows, "mldsa65", lambda r: True) is None
